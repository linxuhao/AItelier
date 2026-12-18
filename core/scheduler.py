# core/scheduler.py
# Project-priority-first scheduler using skillflow.
# Each cron tick picks the highest-priority project with work to do,
# then advances its pipeline via skillflow (advance → claim → execute → confirm).
#
# Wakeup: submit_project/submit_task call wake_scheduler() to trigger
# an immediate tick instead of waiting for the next interval.

import atexit
import logging
import asyncio
import functools
import json
import threading
import time as _time
import weakref
from datetime import datetime
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from skillflow.exceptions import RequiredContextMissing, TerminalRunFenced
from skillflow.identity import owner_is_dead
from api.dependencies import get_db_manager, get_workspace_manager, get_skillflow
from core.dpe_pipeline import PipelineEngine, MaxRetriesExceeded
from core.workspace_manager import DPE_GRAPH_NAME
from aitelier.step_labels import COARSE_MAP
from core import gate_deferral
from core import event_loop_lag

# NB-1 runaway-loop guard: max total step executions before a run is force-failed.
# A normal DPE run is well under this; this only trips on a non-converging loop.
# The constant is defined here so the tick's whole-run valve block evaluates:
# a NameError inside `try { except Exception: pass }` would silently make the
# entire guard dead. The per-instance guard test that would catch this is
# `test_one_instance_re_executed_forever_fails_the_run`.
import os as _os
_MAX_STEPS_PER_RUN = int(_os.getenv("AITELIER_MAX_STEPS_PER_RUN", "300"))
# Per-instance companion: how often ONE step instance may be re-claimed before
# the run is killed with a message blaming the step.
#
# The deferral mechanism parks the run via the tick's early return at
# `deferral["state"] == "silent"` in `_run_skillflow_tick`. Because the tick
# returns BEFORE the valve check (`guard_per_instance_valve`), a step instance
# is never re-claimed during a live episode (measured: 1 claim per instance).
# The valve therefore has nothing to suppress on the deferral path — the prior
# bypass in guard_per_instance_valve was unreachable code and has been removed.
# Proved by: tests/unit/test_gate_deferral_execution_points.py (claims == 0
# while deferring), tests/unit/test_gate_deferral_is_accounted.py, and
# tests/skillflow/test_coding_impl_gate_absence.py (this tick, driven on real
# step rows: one `claimed` event per instance).


_MAX_CLAIMS_PER_INSTANCE = int(_os.getenv("AITELIER_MAX_CLAIMS_PER_INSTANCE", "20"))


# Claim-time failures happen before an executor exists.  In particular, a code
# output step refuses a dirty run worktree and rolls its claim transaction back;
# without a host-side bound, the same pending row raises on every scheduler tick
# forever.  The count itself lives in the durable trace, not in this process.
_MAX_IDENTICAL_CLAIM_PRECONDITIONS = max(1, int(
    _os.getenv("AITELIER_MAX_IDENTICAL_CLAIM_PRECONDITIONS", "3")))
_CLAIM_CONTENTION_BACKOFF_S = max(0.1, float(
    _os.getenv("AITELIER_CLAIM_CONTENTION_BACKOFF_SECONDS", "15")))
_claim_retry_after: dict[tuple[int, str], float] = {}

# ── Provider quota hold ──────────────────────────────────────────────────────
# A spent usage window is the one provider failure that is BOTH certain to clear
# and certain not to clear soon, and the scheduler had no way to express that.
# Every tick re-claimed, every claim burned a step retry against an API that
# could not answer, and after max_retries the run was `failed` — permanently,
# for a condition with a published expiry. Live on 2026-08-26: the jinyong-jianghu
# run died at 00:59 on a quota that reopened at 03:18.
#
# So: park. One process-wide instant (the quota belongs to the API key, not to a
# project), consulted before any project is advanced. The hold is capped so a
# mis-parsed or hostile timestamp can idle the scheduler for hours at most, not
# forever, and every held tick says so in the tick log — "nothing is moving" must
# stay answerable from that one file.
# Deliberately in-process, not persisted: a restart during an outage costs one
# claim, one retry and a re-established hold — self-healing and bounded, which
# is cheaper than a durable hold that can outlive the condition it describes.
_QUOTA_HOLD_UNTIL = 0.0          # epoch seconds; 0 = not held
_QUOTA_HOLD_REASON = ""
_QUOTA_HOLD_MAX = 6 * 3600       # never park longer than this on one report
_QUOTA_HOLD_FALLBACK = 300       # provider named no reset time
_QUOTA_HOLD_GRACE = 30           # don't fire on the exact tick of the reset


def _note_quota_exhausted(err) -> float:
    """Park the scheduler until the provider's window reopens. Returns the hold."""
    global _QUOTA_HOLD_UNTIL, _QUOTA_HOLD_REASON
    import logging
    from datetime import timezone
    from core.llm_quota import quota_reset_at

    reset = quota_reset_at(err)
    if reset is not None:
        until = reset.timestamp() + _QUOTA_HOLD_GRACE
    else:
        until = _time.time() + _QUOTA_HOLD_FALLBACK
    # Clamp: a past instant means the window already reopened (nothing to hold),
    # a wild future one is not trusted further than the cap.
    until = min(until, _time.time() + _QUOTA_HOLD_MAX)

    # The escaping error is the LAST candidate's — the pay-as-you-go tail of the
    # route — so its reset instant is the latest of the bunch. Parking on it
    # idles past the moment the FIRST plan reopens, which is the whole failure
    # this feature exists to avoid, merely postponed. So shorten it to the
    # earliest reopening among the endpoints that could serve THIS model.
    #
    # Scoped to that model's own candidates, which the gateway stamps on the
    # exception, because the process-wide cooldown map spans every model: taking
    # the minimum over all of it let a 5-minute window on the vision judge cut a
    # 5-hour hold on flash, and the run then woke into a still-spent plan once
    # per window until max_retries killed it — exactly the outage this exists to
    # prevent. No stamp (an error from somewhere else) means no shortening.
    try:
        from core.ai_router import endpoint_cooldowns
        candidates = getattr(err, "_aitelier_candidates", None)
        if candidates:
            cooling = endpoint_cooldowns()
            mine = [v for k, v in cooling.items() if k in candidates]
            if mine:
                # `+ _QUOTA_HOLD_GRACE` again, not a bare `min`: the cooldown
                # map stores the RAW reset instant (`_note_endpoint_spent`),
                # while `until` above is grace-padded. Comparing the two forms
                # discarded the grace on every single call, not occasionally —
                # `_note_endpoint_spent` runs before the escaping candidate's
                # `return False`, so that candidate is always in the map at
                # exactly the instant the error names, and always in
                # `_candidates`. The scheduler then woke on the precise tick of
                # the reset, which is the one case the grace was added for.
                until = min(until, min(mine) + _QUOTA_HOLD_GRACE)
    except Exception:                                    # noqa: BLE001
        pass    # no gateway state to consult: the error's own instant stands

    if until <= _time.time():
        return 0.0
    # `max`, so a hold can be extended but never cut short by a later call. The
    # shortening above is therefore WITHIN one call only: two steps failing
    # concurrently in different executor threads, a 5-hour report landing before
    # a 5-minute one, leaves the process parked for 5 hours. Kept deliberately —
    # the hold stops ALL ticks, so releasing it while any model is still spent
    # sends every project back into the wall. Over-waiting costs latency;
    # under-waiting costs the retry budget that the run needs to survive.
    _QUOTA_HOLD_UNTIL = max(_QUOTA_HOLD_UNTIL, until)
    _QUOTA_HOLD_REASON = str(err)[:200]
    logging.getLogger("aitelier.scheduler").warning(
        "provider quota exhausted — holding all ticks for %.0fs (until %s UTC): %s",
        _QUOTA_HOLD_UNTIL - _time.time(),
        datetime.fromtimestamp(_QUOTA_HOLD_UNTIL, timezone.utc).strftime("%H:%M:%S"),
        _QUOTA_HOLD_REASON)
    return _QUOTA_HOLD_UNTIL


def _quota_hold_remaining() -> float:
    """Seconds left on the hold; 0 when the scheduler may run."""
    return max(0.0, _QUOTA_HOLD_UNTIL - _time.time())

# Hung-step detection: warn when a claimed step has run longer than
# timeout_seconds * this multiplier.  Detection runs as its own periodic job
# (`_check_hung_claims`), so a tick waiting on a hung call does not delay it.
_HUNG_WARN_MULTIPLIER = 3
_HUNG_WARNING_COOLDOWN = 120  # seconds between repeated warnings for same step

# Module-level state: track last warning time to avoid log spam
_hung_warnings: dict[tuple, float] = {}  # (run_id, step_id, step_instance_id) -> last_warn_time

# Checkpoint SSE emission guard: track emitted (run_id, step_id) pairs so each
# pause emits exactly once. Cleared when the run leaves "paused", so rejection
# loop-backs and task-goal loops re-pausing the same step re-emit.
_checkpoint_emitted: set[tuple] = set()


db = get_db_manager()
ws = get_workspace_manager()


# Module-level scheduler instance for wake_scheduler()
_scheduler_instance: AsyncIOScheduler | None = None
# Run ids whose generated pipeline has already been registered on completion
# (fire-once guard for the scheduler-owned generator registration hook).
_registered_gen_runs: set[str] = set()
# Per-user scheduler registry for wake support. Its only production caller
# (web_api) was removed 2026-12-18; kept with its tests pending a decision.
_user_scheduler_map: dict[str, AsyncIOScheduler] = {}

# SF-26 / tick serialization. The interval job and the wake-on-confirm 'date'
# job are SEPARATE APScheduler jobs (per-job max_instances=1 does NOT serialize
# them), AND agent steps run in a thread-pool executor (runner.py:
# loop.run_in_executor) while inline tool steps run on the loop — so a tick's
# work spans BOTH the event loop and worker threads. A plain set + "atomic
# check-and-add" only holds for single-thread cooperative asyncio; under
# thread-pool execution two ticks raced and double-advanced the same run
# (version-mismatch reopen loops, concurrent run_tests, the 5_review deadlock).
# A per-project threading.Lock with non-blocking acquire serializes ticks across
# the loop AND threads; acquire(False) returns False for the same loop-thread
# (re-entrant tick during an await) and for any worker thread. Per project (not
# global) so multi-tenant ticks on DIFFERENT runs still proceed concurrently.
from core import run_isolation

_tick_locks: dict[str, threading.Lock] = {}
_tick_locks_meta = threading.Lock()


def _get_tick_lock(project_id: str) -> threading.Lock:
    with _tick_locks_meta:
        lk = _tick_locks.get(project_id)
        if lk is None:
            lk = _tick_locks[project_id] = threading.Lock()
        return lk

# P0-1: cross-process advisory lock so only ONE scheduler runs even if the API
# is (mis)launched with uvicorn --workers N. Multiple AsyncIOSchedulers polling
# the same skillflow.db race the optimistic-version UPDATE in confirm_step and
# corrupt runs ("version mismatch: expected N"). The lock file handle must stay
# open for the process lifetime to hold the lock — keep a module reference.
_scheduler_lock_fh = None


def _scheduler_lock_path():
    """Path to the single-scheduler advisory lock file.

    Overridable via the ``AITELIER_SCHEDULER_LOCK`` env var so the test suite
    (and any isolated deployment) uses its own lock and never contends with a
    running/orphaned AItelier instance holding the production lock.
    """
    override = _os.getenv("AITELIER_SCHEDULER_LOCK")
    if override:
        return override
    from core import datadir
    return datadir.aitelier_home() / "scheduler.lock"


def _acquire_scheduler_lock() -> bool:
    """Try to take the single-scheduler advisory lock (non-blocking).

    Returns True if this process should run the polling scheduler, False if
    another worker already holds it. On platforms without fcntl (e.g. Windows)
    this is a best-effort no-op that returns True.
    """
    global _scheduler_lock_fh
    if _scheduler_lock_fh is not None:
        return True  # already held by this process
    try:
        import fcntl
        fh = open(_scheduler_lock_path(), "w")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            fh.close()
            return False
        _scheduler_lock_fh = fh  # hold it for the process lifetime
        return True
    except Exception:
        # fcntl missing or any unexpected error → don't block startup.
        return True


# Whole-process single-instance lock (data-dir scoped). Unlike the scheduler
# lock above (which gracefully degrades a 2nd uvicorn worker to read-only), this
# one is meant to FAIL-FAST the entire backend: exactly ONE AItelier backend may
# run per data directory. Host + Docker bind-mount ~/.AItelier at the same path
# → same inode → flock is mutually exclusive across host AND container. Held for
# the process lifetime via a module-level fd; the OS releases it when the process
# dies. This guarantees a stray/second backend can never silently shadow the real
# (Cloudflare-fronted) one — if the real one is down, it is unambiguously down.
_instance_lock_fh = None


def _instance_lock_path():
    """Path to the single-backend lock file (overridable via AITELIER_INSTANCE_LOCK
    so the test suite uses its own and never contends with a running instance)."""
    override = _os.getenv("AITELIER_INSTANCE_LOCK")
    if override:
        return override
    from core import datadir
    return datadir.aitelier_home() / "aitelier.lock"


def acquire_instance_lock() -> bool:
    """Take the single-backend lock (non-blocking).

    Returns True if this process is the sole backend, False if another already
    holds it. Held for the process lifetime (auto-released on death). On platforms
    without fcntl this is a best-effort no-op that returns True.
    """
    global _instance_lock_fh
    if _instance_lock_fh is not None:
        return True  # already held by this process (re-entrant)
    try:
        import fcntl
        fh = open(_instance_lock_path(), "w")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            fh.close()
            return False
        _instance_lock_fh = fh  # hold for process lifetime
        return True
    except Exception:
        return True


def wake_scheduler(owner_email: str = None):
    """Trigger an immediate scheduler tick."""
    if owner_email and owner_email in _user_scheduler_map:
        sched = _user_scheduler_map[owner_email]
        if sched and sched.running:
            sched.add_job(
                functools.partial(poll_and_execute_owner, owner_email),
                'date', run_date=datetime.now(),
            )
            return
    if _scheduler_instance and _scheduler_instance.running:
        _scheduler_instance.add_job(poll_and_execute, 'date', run_date=datetime.now())


def _get_event_bus():
    import core.event_bus as eb_module
    return eb_module.event_bus


# ── Backward-compat shims ──────────────────────────────────────────

def run_project_step_sync(project_id: str, step_id: str, loop=None):
    """Legacy shim: execute one planning step via skillflow.

    Kept for tests and backward compat. New code should use the
    skillflow-based _execute_skillflow_tick path directly.
    """
    from aitelier.runner import AgentStepRunner
    from skillflow.core import ClaimedStep, ClaimToken, StepResult

    sf = get_skillflow()
    run_id = _get_or_create_skillflow_run(project_id)
    if not run_id:
        return

    sf.advance_run(run_id)
    try:
        claimed = sf.claim_next_step(run_id)
    except Exception:
        # A persistent failure here silently stalls the run (no claim → no
        # execution) with no other signal.
        import logging
        logging.getLogger("aitelier.scheduler").warning(
            "claim_next_step failed for run %s", run_id, exc_info=True)
        return
    if claimed is None:
        return

    runner = AgentStepRunner(
        db_manager=db, workspace_manager=ws,
        agent_factory=None, prompt_assembler=None,
        event_bus=_get_event_bus(),
    )

    try:
        result = asyncio.get_event_loop().run_until_complete(
            runner.execute(claimed)
        ) if loop is None else None

        if loop is not None:
            import asyncio as _asyncio
            future = _asyncio.run_coroutine_threadsafe(runner.execute(claimed), loop)
            result = future.result(timeout=600)
    except RuntimeError:
        # No event loop — run sync in thread
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(
                lambda: asyncio.new_event_loop().run_until_complete(
                    runner.execute(claimed)
                )
            )
            result = future.result(timeout=600)

    sf.confirm_step(claimed.token, result)


def run_task_step_sync(task_id: int, task: dict, loop=None):
    """Legacy shim: execute one task step via skillflow."""
    run_project_step_sync(task["project_id"], task.get("current_step", "t_plan"), loop)


# ── Skillflow-based scheduler tick ──────────────────────────────────

def _sync_task_manifest_to_db(project_id: str):
    """Read task specs from 3/tasks/ card files and sync to DB.

    AT-26: task details are stored in individual tasks/{id}.json card files
    (full spec: requirements, interface contract, artifact, dependencies).
    tasks_manifest.json is a lightweight index (execution_order + one-line
    descriptions).  We read the card files for the full spec; fall back to
    the manifest's tasks array only when card files are absent.
    """
    try:
        import json as _json, hashlib
        ws = get_workspace_manager()
        # Read step 3 from the project's ACTUAL config, not the hardcoded base:
        # a composed addon config (e.g. dpe_game = dpe_default_v2 + game_harness)
        # writes its steps under `.../<config_name>/3/`, so keying on
        # DPE_GRAPH_NAME looked in the wrong dir, found no manifest, and left the
        # project's task list empty in the UI for every non-base config.
        _proj = db.get_project(project_id)
        _graph = (_proj.get("config_name") if _proj else None) or DPE_GRAPH_NAME
        final_3 = ws.get_final_path(project_id, "3", _graph)
        tasks_dir = final_3 / "tasks"
        mf = final_3 / "tasks_manifest.json"
        if not mf.exists():
            return
        manifest_data = _json.loads(mf.read_text(encoding="utf-8"))
        manifest = {
            "tasks": [],
            "execution_order": manifest_data.get("execution_order", []),
        }
        # Read full task specs from individual card files (primary source)
        if tasks_dir.exists():
            for tf in sorted(tasks_dir.glob("*.json")):
                try:
                    card = _json.loads(tf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                # A card's identity is its FILENAME; the body may omit "id".
                # Without this, sync_tasks_from_manifest falls back to the
                # literal "task" for every card: completion (matched by
                # manifest_key) can never be written back, and the dependency
                # id_map collapses to one entry. Measured on jinyong-loop
                # 2026-09-01 — 13 rows, all keyed "task", all stuck pending.
                if isinstance(card, dict) and not card.get("id"):
                    card["id"] = tf.stem
                manifest["tasks"].append(card)
        # Fallback: if no card files exist, use manifest's lightweight tasks array
        if not manifest["tasks"]:
            manifest["tasks"] = manifest_data.get("tasks", [])
        if not manifest["tasks"]:
            return

        # Resync only when content changed
        digest = hashlib.sha256(
            _json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        marker = final_3 / ".tasks_synced_hash"
        existing = db.list_tasks_by_project(project_id)
        if existing and marker.exists() and marker.read_text(encoding="utf-8").strip() == digest:
            return
        # Merge, preserving completed tasks. On a goal-loop re-decomposition the PM
        # often writes only the new/changed cards; a delete-all+recreate would wipe
        # the completed history from the UI ("old tasks disappear"). sync_* keeps
        # completed rows (matched by manifest_key) and only (re)creates the rest.
        db.sync_tasks_from_manifest(project_id, manifest)
        marker.write_text(digest, encoding="utf-8")
    except Exception:
        pass  # Best-effort; tasks remain file-only

def _sf_statement_lock(sf):
    """`sf._lock` — the only thing that serialises statements on `sf._conn`.

    SkillFlow opens ONE connection for the whole process
    (`sqlite3.connect(db_path, check_same_thread=False)`) and guards it with a
    `threading.RLock`; the scheduler's prologue, the 30 s supervisor and inline
    tools all issue statements on that one connection from different threads.
    The connection's per-connection statement cache is keyed by SQL TEXT, so two
    threads running the SAME text are handed the SAME prepared statement: one
    thread's reset/bind/step lands inside the other, SQLite reports
    SQLITE_MISUSE, and CPython raises `InterfaceError: bad parameter or other
    API misuse` (measured 2026-11-18, issue iss-c79deaa9f8a84ad5 — two ticks for
    two different free projects, both on `asyncio.to_thread` workers, both in
    `_get_or_create_skillflow_run`). So every host statement on that connection
    is issued inside this lock, and the lock is held for the statement only:
    never across an `await`, never across the `/proc` owner probe, never across
    `db.get_project` (a different database) and never across the engine's own
    isolation calls. It is a re-entrant lock, so nesting inside a site that
    already holds it (`_fail_unstarted_isolation_run`, registration) is safe.

    A missing `_lock` is REFUSED, loudly. It used to fall back to
    `contextlib.nullcontext`, which silently disabled the whole protection: a
    future engine that renames (or drops) `_lock` would put every host statement
    back on the unlocked connection, and the symptom would be the same
    `InterfaceError` this exists to prevent — with nothing anywhere naming the
    cause. So the lookup raises an `AttributeError` that says which attribute is
    missing and why it cannot be worked around, and logs it on the scheduler
    logger first, because three call sites (`_has_active_claim`,
    `_has_unsettled_operation`, `_sync_task_statuses`) catch `Exception` by
    design and would otherwise swallow the refusal. A stand-in engine that has
    no connection either (`_conn`, and therefore no statement to serialise) must
    be given a `_lock` too, or the guard reports it — an engine whose `_conn`
    is real but whose lock is not is exactly the state this must never run in.
    The branch is witnessed by
    `tests/unit/test_scheduler_skillflow_connection_lock.py`.
    """
    lock = getattr(sf, "_lock", None)
    if lock is None:
        missing = (f"{type(sf).__module__}.{type(sf).__qualname__} has no "
                   "`_lock` (or it is None): the shared SQLite connection "
                   "cannot be serialised, so the scheduler refuses to issue a "
                   "statement on it unlocked (`_sf_statement_lock`). A renamed "
                   "lock must be handled here, not silently skipped.")
        logging.getLogger("aitelier.scheduler").error("%s", missing)
        raise AttributeError(missing)
    return lock


def _get_or_create_skillflow_run(project_id: str) -> str | None:
    """Get the skillflow run_id for a project, creating or reactivating one if needed.

    A9 fix: skillflow's get_run_by_project filters out completed/failed
    runs. If a project was already completed, the scheduler used to
    see "no active run" and silently create a fresh one — restarting
    the whole pipeline from Step 1. This is wrong: the project is
    done. We now look at the most recent run of any status, and:
      - if it's running/paused, return as-is
      - if it's failed/reactivate, return after reactivate
      - if it's completed, return None so the caller (and the project
        status API) shows the project is done — no fresh run
    """
    sf = get_skillflow()
    project = db.get_project(project_id)
    if not project:
        return None
    config_name = project.get("config_name") or "dpe_default_v2"

    # Skillflow's get_run_by_project only sees active runs; we need
    # ANY recent run (including completed) to detect the "already done"
    # case. Query skillflow_runs directly.
    #
    # Scoped to THIS project's pipeline graph. Without the graph_name filter a
    # project's `meta_conversation` run counts as "the project's most recent
    # run" — and a completed meta run then reads as "pipeline already done", so
    # the tick returns None forever and the real pipeline never advances. That
    # is invisible in the normal ordering (meta is created first, so the DPE run
    # is always newer), and fires the moment a meta run is created or re-run
    # after the pipeline run exists. Live: jinyong-turn, 2026-08-22 — a DPE run
    # created at 11:45 sat at gh_scaffold while a meta run finalized at 11:47
    # answered this query.
    with _sf_statement_lock(sf):
        row = sf._conn.execute(
            """SELECT id, status FROM skillflow_runs
               WHERE project_id = ? AND graph_name = ?
               ORDER BY created_at DESC LIMIT 1""",
            (project_id, config_name),
        ).fetchone()
    if row:
        run_id, status = row[0], row[1]
        if status in ("running", "paused"):
            return run_id
        if status == "failed":
            # NB-5: do NOT auto-reactivate failed runs on every poll. That made a
            # force-failed / runaway / aborted run resume forever on the next tick
            # (and on server restart). A failed run stays dormant; only an explicit
            # user retry (POST /api/projects/{pid}/retry, which calls
            # reactivate_run) brings it back.
            return None
        if status == "completed":
            # Pipeline already done — do NOT create a fresh run.
            return None

    # No run at all (shouldn't happen for projects that went through
    # submit_project) — create one.

    # Gate: don't create a run for a project whose brief does not exist yet.
    # Creating one makes the first Researcher (step 1) run without a
    # [Project Brief] — or, when step 1 imports the goals with `required: true`,
    # fail on its very first claim.
    #
    # Two checks, because the FLAG and the FACT are maintained by different code.
    # `meta_state='drafting'` is set by the meta agent's create_project path and
    # cleared when the brief is approved. Any other way of creating a project —
    # `POST /api/projects`, a public endpoint that validates repo inputs and is
    # perfectly legitimate — never sets it, so the flag reads "ready" for a
    # project that has no brief at all.
    #
    # Live 2026-08-27, jinyong-creation: created via POST /api/projects with
    # config_name=dpe_game; one second later the poller started a run that died
    # on its first claim — "Required context source resolved to no content:
    # finalize". The guard for exactly this already existed in
    # `start_config_run`, which refuses rather than hand back a run id that will
    # never claim a step; the poller's own creation path never grew it.
    #
    # So ask the artifact, not the flag. And SAY SO: returning None here is
    # otherwise completely silent — no run, no tick line, a project that simply
    # never moves, which is the state the tick log exists to make readable.
    if project.get("meta_state") == "drafting":
        tick_log(project_id, "awaiting_brief", reason="meta_state=drafting")
        return None
    try:
        from core.run_launcher import missing_cross_config_inputs
        missing = missing_cross_config_inputs(sf, config_name, project_id)
    except Exception:
        missing = []          # never let the guard itself stop a healthy project
    if missing:
        tick_log(project_id, "awaiting_brief", config=config_name,
                 reason="; ".join(f"{m['output']} from config '{m['config']}'"
                                  for m in missing))
        return None

    # …and the same question for the seed this config feeds ITSELF, which the
    # guard above cannot ask: `missing_cross_config_inputs` skips same-config
    # sources by an explicit decision ("those are the run's own seed/step
    # output"), correct for a step output and wrong for the seed, which no step
    # of this graph will ever write. Only a launcher writes it.
    #
    # Live 2026-09-05, wuxia-m1-original-map: `POST /api/projects` registered an
    # existing repo with config_name=coding_impl at 09:08:04 and this function
    # created + started a run at 09:08:05, before the driver could write the
    # approved plan. `coding_impl` declares `seed_file: plan.md`, its implement
    # step reads `{config: coding_impl, output: plan.md}`, and that source was
    # not `required`, so ContextResolver resolved it to empty rather than raising
    # and the step claimed cleanly. An agent with no plan then spent 95 s
    # deciding what to do to a worktree no maker was allowed to touch.
    #
    # WAIT, do not fail. Registration and launch are legitimately separate
    # operations, so "not seeded yet" is a normal intermediate state, not an
    # error — and waiting also covers the launcher's own window, where a tick
    # landing mid-`start_config_run` backs off and the next one proceeds.
    try:
        from api.dependencies import get_config_registry
        from core.seed_publication import (reads_own_seed, seed_dir,
                                           seed_is_published)
        _manifest = get_config_registry().get(config_name)
        _seed_file = getattr(_manifest, "seed_file", "") if _manifest else ""
        # This decides whether to CREATE the run, so there is no run to
        # resolve by yet — and the question ("does this config read its own
        # seed?") is about the config as registered now, which is the graph the
        # run about to be created is pinned to.
        # by-name-ok: no run exists yet; creation time
        _gated = bool(_seed_file) and reads_own_seed(
            sf._get_resolver(config_name).graph, config_name, _seed_file)
    except Exception:
        _gated, _seed_file = False, ""    # never let the guard itself stop a run
    if _gated:
        _ok, _why = seed_is_published(seed_dir(sf, project_id, config_name),
                                      _seed_file)
        if not _ok:
            tick_log(project_id, "awaiting_seed", config=config_name,
                     seed=_seed_file, reason=_why)
            return None

    from core.seed_publication import review_seed_context, seed_dir
    try:
        review_context = review_seed_context(seed_dir(sf, project_id, config_name), config_name)
    except (OSError, ValueError) as exc:
        tick_log(project_id, "review_input_refused", reason=str(exc))
        return None
    run_id = sf.get_or_create_run(config_name, project_id, {
        "project_id": project_id,
        "brief": project.get("brief", ""),
        **review_context,
    })

    # Decide and provision what this run works in, BEFORE it can claim a step.
    # Idempotent, so a resume returns the same tree and touches no git; and it
    # is the last thing that can refuse, because everything after this point
    # writes somewhere.
    #
    # Fail CLOSED and say so in the tick log. The alternative — start the run
    # anyway — is a run advancing against the shared checkout, which is the
    # defect isolation exists to remove, and it would be invisible.
    try:
        run_isolation.ensure_for_run(
            db, run_id=run_id, project_id=project_id, config_name=config_name,
            repo_mode=_repo_mode_of(config_name))
    except Exception as e:
        reason = f"Isolation failed before launch: {type(e).__name__}: {e}"
        # A pending run is not selected by the poller. Leave an explicit
        # terminal owner so State can reconcile and the director can choose a
        # corrected NEW attempt; never retry or fall back to the shared tree.
        try:
            _fail_unstarted_isolation_run(sf, run_id, project_id, config_name, reason)
        except Exception:
            logging.getLogger("aitelier.scheduler").warning(
                "could not settle isolation failure for run %s", run_id, exc_info=True)
        tick_log(project_id, "isolation_failed", run=run_id[:8], reason=reason[:300])
        return None

    run = sf.get_run(run_id)
    if run and run["status"] == "pending":
        from core.skillflow_host import start_with_ledger
        start_with_ledger(sf, run_id, db)
    return run_id


def _fail_unstarted_isolation_run(sf, run_id: str, project_id: str,
                                  config_name: str, reason: str) -> bool:
    """Settle only this launch's untouched run; retain on uncertain ownership.

    The host has one controller. Its SkillFlow lock prevents a same-instance
    start/admission between observation and failure; it is not a cross-process
    lock. Existing running work must never be cancelled by a launch refusal.
    """
    with sf._lock:
        run = sf.get_run(run_id)
        if (not run or run.get("project_id") != project_id
                or run.get("graph_name") != config_name
                or run.get("status") != "pending" or run.get("started_at")
                or run.get("cancel_requested_at")):
            return False
        steps = sf.get_steps(run_id)
        if not steps or any(s.get("status") != "pending" or s.get("claim_epoch")
                            or s.get("claimed_at") or s.get("claimed_by")
                            or s.get("retry_count") or s.get("completed_at")
                            for s in steps):
            return False
        audit = sf.audit_operation_owners(run_id)
        if (not isinstance(audit, dict) or audit.get("lost") != []
                or audit.get("unknown") != [] or type(audit.get("alive")) is not int
                or audit["alive"] != 0):
            return False
        if sf.get_run(run_id) != run:
            return False
        result = sf.fail_run(run_id, reason)
        return result.get("outcome") == "stopped"


def _reconcile_lease(project_id: str, run_id: str) -> None:
    """Best-effort release of a finished run's checkout lease.

    Best-effort is safe in ONE direction only, and that is the direction this
    has: the reconciler retains the lease whenever it cannot verify that the run
    is terminal and drained, so a failure here leaves a checkout held (an
    operator can release it) rather than released early (two writers).
    """
    try:
        from api.dependencies import get_skillflow
        released, why = run_isolation.reconcile_run_lease(
            db, get_skillflow(), run_id)
        if released:
            tick_log(project_id, "lease_released", run=run_id[:8],
                     reason=why[:200])
    except Exception:
        import logging
        logging.getLogger("aitelier.scheduler").warning(
            "lease reconciliation failed for run %s", run_id, exc_info=True)


def _repo_mode_of(config_name: str) -> str:
    """What the CONFIG declares about producing code — never inferred."""
    try:
        from api.dependencies import get_config_registry
        manifest = get_config_registry().get(config_name)
        return getattr(manifest, "repo_mode", "code") or "code"
    except Exception:
        return "code"


def recover_leases_on_startup():
    """Release the leases of runs that ended while the process was gone.

    A lease is a row, so it survives the crash that stranded it; nothing else
    would ever revisit it, and what the operator sees is a checkout nobody is
    using with every write refusing. Each one is still verified individually —
    terminal AND drained — so a run that was mid-drain when the process died
    keeps its checkout, which is the case this must not get wrong.
    """
    try:
        from api.dependencies import get_skillflow
        report = run_isolation.reconcile_all_leases(db, get_skillflow())
    except Exception:
        import logging
        logging.getLogger("aitelier.scheduler").warning(
            "startup lease reconciliation failed", exc_info=True)
        return
    for rid in report.get("released", []):
        tick_log("", "lease_released", run=rid[:8], reason="startup")
    for r in report.get("retained", []):
        tick_log("", "lease_retained", run=r["run_id"][:8],
                 reason=r["reason"][:200])


def recover_claims_on_startup():
    """Reopen the claims a dead process left behind — and only those.

    The server is a singleton (enforced by the scheduler advisory lock), so any
    step still 'claimed' at startup was claimed by a process that no longer
    exists. Reopening it is right. Reopening it BLINDLY is not, and the two
    corrections below are each a live incident on jinyong-hud, 2026-08-27.

    1. ONE INSTANCE PER STEP. skillflow appends a new step row per instance and
       claims with `WHERE run_id = ? AND step_id = ? AND status = 'pending'` —
       keyed by step id, not by row. Resetting an OLD instance to pending
       therefore does not restore history, it creates a second claimable row for
       the same node. Measured: `5_vision_human` had instance 1504 (last really
       finished 20:20) revived alongside the live instance 1564. At 01:23:10 the
       engine claimed the zombie, the completion landed on the live row, and
       1504 sat 'claimed' forever. Only the newest instance is reopened now;
       older ones are closed as failed, which is what they are.

    2. A RUN KEEPS ITS POINTER. `current_node` was nulled for every run
       touched. On a run paused at a checkpoint the reaped claim says nothing
       about where the run sits, and the host identifies the pending checkpoint
       from that pointer — so a restart during a checkpoint made the checkpoint
       unanswerable from the SPA, the CLI, the butler and MCP alike, with no way
       to resume. (The read side now falls back to the newest completed
       checkpoint step; this stops destroying the pointer in the first place.)
    """
    sf = get_skillflow()
    try:
        # r9, 2026-09-12: 5_final_test's first run_tests was still admitted
        # when restart recovery reset its claim to pending. The scheduler then
        # admitted a second run_tests at 21:43:29; only at 21:43:54 did the
        # periodic audit record that the old owner was lost. Reconcile FIRST and
        # retain every claim whose run still has an operation. Owner death or an
        # unobservable owner does not prove a subprocess/effect ended.
        if hasattr(sf, "reconcile_active_operations"):
            sf.reconcile_active_operations(
                trigger="startup_before_claim_recovery")
        else:
            sf.audit_operation_owners()
        active_runs = {
            row["run_id"] for row in sf._conn.execute(
                "SELECT DISTINCT run_id FROM skillflow_active_ops").fetchall()
        }
        stale = sf._conn.execute(
            "SELECT id, run_id, step_id FROM skillflow_steps "
            "WHERE status = 'claimed' ORDER BY id"
        ).fetchall()
        if not stale:
            return
        # The newest row per (run, step) is the live instance; the rest are
        # history that a blind reset would turn into duplicate claimables.
        newest: dict[tuple[str, str], int] = {}
        for row in stale:
            newest[(row["run_id"], row["step_id"])] = max(
                newest.get((row["run_id"], row["step_id"]), 0), row["id"])
        reopened = superseded = 0
        with sf._lock:
            for row in stale:
                if row["run_id"] in active_runs:
                    continue
                live = newest[(row["run_id"], row["step_id"])] == row["id"]
                if live:
                    sf._conn.execute(
                        """UPDATE skillflow_steps SET status = 'pending',
                           version = version + 1, claimed_at = NULL,
                           claimed_by = NULL, updated_at = datetime('now')
                           WHERE id = ?""", (row["id"],))
                    reopened += 1
                else:
                    sf._conn.execute(
                        """UPDATE skillflow_steps SET status = 'failed',
                           version = version + 1, claimed_at = NULL,
                           claimed_by = NULL, last_error = ?,
                           updated_at = datetime('now')
                           WHERE id = ?""",
                        ("superseded instance of this step, left claimed by a "
                         "process that died; a newer instance is live",
                         row["id"]))
                    superseded += 1
                # Reopening a claim does not change its execution position.
                # In particular a rejected checkpoint has an older completed
                # sibling: clearing its pointer replays that old checkpoint.
            sf._conn.commit()
        logging.getLogger("aitelier.scheduler").info(
            f"Startup recovery: reopened {reopened} claim(s), closed "
            f"{superseded} superseded instance(s)"
        )
    except Exception:
        # Fail closed. Reopening before owner reconciliation is the exact order
        # that replayed r9's long run_tests beside its orphaned child process.
        logging.getLogger("aitelier.scheduler").warning(
            "startup operation reconciliation failed; claims retained",
            exc_info=True)


def _has_unsettled_operation(sf, run_id: str) -> bool:
    try:
        # Statement only: see `_sf_statement_lock`. Reached from the tick's
        # `asyncio.to_thread(_has_active_claim, ...)`, i.e. from an executor
        # worker, and the text is identical for every run on every tick.
        with _sf_statement_lock(sf):
            return sf._conn.execute(
                "SELECT 1 FROM skillflow_active_ops WHERE run_id = ? LIMIT 1",
                (run_id,),
            ).fetchone() is not None
    except Exception:
        return False


def _has_active_claim(sf, run_id: str) -> bool:
    """Is somebody still working on a step of this run?

    Ask the owner, not the clock. Every claim records the process that made it
    — `skillflow_steps.claimed_by` carries host, pid, boot id, pid namespace
    and process start time — so "is the worker still working?" has a real
    answer, and the answer does not expire.

    It used to be a stopwatch: a claim counted as in-flight only while it was
    younger than the node's `timeout_seconds` (600 s otherwise). Past that the
    tick walked straight into a step that was still executing, because the only
    thing the guard actually knew was how long ago the claim was made. Agent
    steps legitimately run past ten minutes here (measured: 1367 s), so the
    window expired on healthy work routinely.

      alive   → in flight. The tick returns and the next one asks again.
      dead    → NOT in flight, whatever the clock says: nothing is running, so
                let the tick proceed and let skillflow's reaper reset the row.
      unknown → no identity to probe (a pre-1.5.36 claim, another kernel boot,
                no /proc). Fall back to the old window, which is all there was
                before and is still the only thing available there.
    """
    # An admission is stronger than a claim clock or owner probe: until its own
    # finally or an evidence-bearing release settles it, no driver may re-enter
    # the run even when the claim owner is dead or unobservable.
    if _has_unsettled_operation(sf, run_id):
        return True
    try:
        # Statement only — the lock is NOT held across the `/proc` owner probe
        # below (`owner_is_dead`), nor across the resolver lookup that follows
        # it: both are slow and neither touches the connection's statement
        # cache. Two ticks for two projects issue this identical text on two
        # executor workers, which is the next collision after
        # `_get_or_create_skillflow_run` (measured 2026-11-18).
        with _sf_statement_lock(sf):
            row = sf._conn.execute(
                "SELECT step_id, claimed_at, claimed_by FROM skillflow_steps "
                "WHERE run_id = ? AND status = 'claimed' LIMIT 1",
                (run_id,),
            ).fetchone()
        if not row:
            return False

        # An INLINE tool claim is owned by this very server process, so
        # `owner_is_dead` can never say yes while the server runs: an abandoned
        # one is in flight forever and every tick for that project returns
        # `active_claim`. Live on jinyong-hud, 2026-08-27: an orphaned
        # `5_vision_human` claim blocked the project for 66 minutes and would
        # not have released on its own. The identity probe exists for AGENT
        # turns, which legitimately run past ten minutes (measured: 1367 s);
        # an inline tool call is a synchronous call inside one claim, so the
        # node's own timeout is a real bound for it and the clock is the honest
        # question to ask.
        owner = row["claimed_by"] or ""
        if not owner.startswith("tool-inline"):
            dead = owner_is_dead(owner)
            if dead is not None:
                return not dead

        # Unknown owner — the pre-identity fallback, unchanged.
        # Look up the step node's configured timeout to use as the window.
        # Default 600 s covers all DPE steps (max configured is 300 s).
        window_s = 600
        try:
            resolver = sf._get_resolver_for_run(run_id)
            node = resolver.get_node(row["step_id"])
            if node and node.timeout_seconds > 0:
                window_s = node.timeout_seconds
        except Exception:
            pass

        # Use Python strftime (ISO 8601) to match skillflow's claimed_at format.
        # SQLite datetime() produces space-separated format which compares
        # incorrectly against the T-separated ISO timestamps skillflow stores.
        import time as _time
        threshold = _time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            _time.gmtime(_time.time() - window_s),
        )
        with _sf_statement_lock(sf):
            claimed = sf._conn.execute(
                "SELECT 1 FROM skillflow_steps "
                "WHERE run_id = ? AND status = 'claimed'"
                "  AND claimed_at > ? "
                "LIMIT 1",
                (run_id, threshold),
            ).fetchone()
        return claimed is not None
    except Exception:
        return False


# ── Hung-step detection ─────────────────────────────────────────────

def _claimed_step_row(sf, run_id: str):
    """This run's claimed step row: the statement, on a worker thread.

    Split out of `_check_hung_claims` so BOTH halves hold: the read is issued
    under `sf._lock` (`_sf_statement_lock` — the text repeats on every firing,
    so a second thread can be handed the same prepared statement), and it is
    issued off the event loop, so the loop never waits for a lock the engine may
    be holding for a whole registration transaction.
    """
    with _sf_statement_lock(sf):
        return sf._conn.execute(
            "SELECT id AS step_instance_id, step_id, claimed_at "
            "FROM skillflow_steps "
            "WHERE run_id = ? AND status = 'claimed' LIMIT 1",
            (run_id,),
        ).fetchone()


async def _check_hung_claims():
    """Periodic supervisor: RECLAIM dead claims, warn about merely tardy ones.

    Runs as its own 30 s interval job, not from inside a poll or a tick. A tick
    waiting on a hung LLM call waits in its own task (`_detached_ticks`), and
    `poll_and_execute` returns once it has dispatched, so neither holds this
    job's slot or delays its next run. That independence was
    the right instinct and, until now, entirely wasted: skillflow's reaper
    (recover_stale_claims) was called from exactly ONE place — the top of
    advance_run — and _run_skillflow_tick returns before reaching it on five
    paths (run_start_failed, no_run, active_claim, and both runaway valves).
    Combine that with one-project-per-tick and the consequence is that whenever
    the single project the poller picked merely LOOKED in-flight, nothing was
    swept anywhere in the system that tick — including a genuinely dead claim on
    a different project. So the loop with the right cadence could not reclaim and
    the code that could reclaim had the wrong cadence, and the only cure left in
    the runbook was "restart the container" (used three times on 2026-08-22).

    Policy — two signals, never merged:
      - DEAD: the process named in `claimed_by` is gone — checked against the OS,
        not the clock (skillflow.identity). Reaped back to 'pending' — reap is not
        fail: the step did not fail, its owner vanished, and those are different
        facts. A claim whose owner cannot be probed at all (pre-identity row,
        other kernel boot, no /proc) still falls back to the silence lease.
      - TARDY: alive, but claimed for longer than timeout_seconds *
        _HUNG_WARN_MULTIPLIER. There is nothing to reclaim (it is alive), so it is
        only warned about — the early signal that a step is going long, which is
        worth keeping precisely because the reaper will never fire on it.
        This sentence was already written here and was already untrue: the reaper
        DID fire on live steps, because it was reading the activity clock, and an
        agent step inside a single ten-minute LLM call emits no trace to
        heartbeat with. 8 reclaims against 13 t_impl executions on one run, each
        one throwing away work that was still being done.
      Operation-owner reconciliation runs first. The reap follows, so anything
      the warning scan still finds 'claimed' is under the reclaim threshold.
      - Warnings are rate-limited by _HUNG_WARNING_COOLDOWN to avoid log spam.

    EVERY ENGINE CALL IN THIS BODY RUNS IN A WORKER THREAD
    (`asyncio.to_thread`), and that is the fix for 2026-11-18T11:25-11:52Z, not
    a style preference. skillflow's store takes its own global lock on the way
    into a read (`skillflow/core.py:662 _ro` -> `with self._lock:`), and a
    WORKER thread holds it for the whole of its own engine call — one
    `_sweep_ended_leases` -> `run_isolation.reconcile_all_leases` ->
    `get_run` is enough. Calling the engine from here put the loop thread in
    that un-timed wait: the watchdog dump
    `loop-stack-20261118T114939.873511Z-p7-111.log` ends at
    `scheduler.py:960 _check_hung_claims` -> `skillflow_host.py:582` ->
    `skillflow/core.py:2146 audit_operation_owners` -> `_ro` -> `with
    self._lock:`, and the loop served nothing for minutes (lag 165 s / 132 s /
    83 s / 79 s / 72 s, `/health` timing out at 15 s, two driver children dead).
    A 5 s supervisor may WAIT for the engine; it may not do it ON the loop.

    The host's OWN statement in this body — the claim scan, issued in
    `_claimed_step_row` — is the one call that also needs the statement lock:
    its text repeats on every firing, so two threads can be handed the same
    prepared copy of it. It takes `sf._lock` through `_sf_statement_lock`, on a
    worker thread like everything else here, never on the loop. The engine's
    own calls below (`reconcile_active_operations`, `recover_stale_claims`,
    `list_runs`) take the engine lock themselves: that lock is theirs, and the
    host's statements are not what it serializes.

    Thread affinity: skillflow's connection is `check_same_thread=False` and
    every statement is already serialized by the engine's own lock, which is
    the same boundary `_advance_off_the_loop` has used for agent steps and the
    three reads above this job already use (`_get_or_create_skillflow_run`,
    `_has_active_claim`, `_parked_checkpoint`). Nothing about the order, the
    try/except arms, the log sentences or the cadence changes — only the
    thread each call waits on.
    """
    import time as _time
    import datetime as _dt
    import logging
    logger = logging.getLogger("aitelier.scheduler")

    try:
        sf = get_skillflow()

        # Operation reconciliation precedes claim recovery. The production
        # AItelierSkillFlow also fences advance_run/claim_next_step, so even if
        # SkillFlow resets a dead claim to pending, it cannot be claimed or
        # admitted while the old operation remains unsettled.
        try:
            if hasattr(sf, "reconcile_active_operations"):
                _ops = await asyncio.to_thread(
                    sf.reconcile_active_operations,
                    trigger="periodic_before_claim_recovery")
            else:
                _ops = await asyncio.to_thread(sf.audit_operation_owners)
        except Exception as e:                                   # noqa: BLE001
            logger.warning("operation-owner reconciliation failed; claim "
                           "recovery skipped: %s", e)
            return

        # Reap after reconciliation. SkillFlow's reaper is safe to run on a
        # fixed interval (activity clock + the never-stale tool guard); it just
        # had nowhere to run FROM. Returns the run ids it reset to pending.
        try:
            reclaimed = await asyncio.to_thread(
                sf.recover_stale_claims, sf._stale_threshold) or []
        except Exception as e:
            reclaimed = []
            logger.warning("stale-claim reclaim failed: %s", e)

        # Admitted side-effect operations whose owner is gone. This OBSERVES and
        # REPORTS; it retires nothing and completes no cancellation.
        #
        # The reason it must not is the whole point: the owner's death proves the
        # owner PROCESS ended, and the contract is about EFFECTS. `repo_apply`
        # runs `git add` / `git commit` through subprocess, and a child can
        # outlive its parent — so retiring the last record on owner death would
        # terminalise the run and report `stopped`, which means *no remaining
        # effects*, while a commit could still be landing. A lost owner needs an
        # operator (`SkillFlow.release_operation`, with evidence that the effects
        # have stopped), and saying so is the truthful answer.
        #
        # It runs here, on this loop's own 30 s cadence, because a requested
        # cancellation forbids claiming — a path that depended on claiming could
        # never run when it matters. Independence is not evidence; visibility is
        # all this provides.
        if _ops.get("lost"):
            logger.warning("admitted operation(s) whose owner is GONE remain "
                           "recorded and still block retry/cancellation — "
                           "operator release required: %s",
                           ", ".join(_ops["lost"]))
        if _ops.get("unknown"):
            logger.warning("admitted operation(s) with an unobservable owner "
                           "remain recorded (not assumed gone): %s",
                           ", ".join(_ops["unknown"]))
        for _rid in reclaimed:
            try:
                _pid = (await asyncio.to_thread(sf.get_run, _rid)
                        or {}).get("project_id") or "unknown"
            except Exception:
                _pid = "unknown"
            # Into the tick log next to the other outcomes: that file exists so
            # "nothing is moving" is answerable from one place, and a reclaim is
            # the single most load-bearing thing that can happen to a stuck run.
            tick_log(_pid, "reclaimed", run=str(_rid)[:8], reason="owner_gone")
            logger.warning(
                "RECLAIMED abandoned claim: project=%s run=%s — the process "
                "that held it is gone; reset to pending, no restart needed",
                _pid, _rid)

        # Scan all running skillflow runs
        runs = await asyncio.to_thread(sf.list_runs, status="running")
        if not runs:
            return

        for run in runs:
            run_id = run["id"]
            project_id = run.get("project_id", "unknown")

            # Find any claimed step in this run. `step_instance_id` IS the
            # skillflow_steps row id — skillflow only spells it that way in
            # skillflow_trace (core.py: "step_instance_id": step_row["id"]).
            # skillflow_steps has no such column, so this SELECT raised
            # OperationalError on EVERY run and the bare `except: continue`
            # below swallowed it, silently reducing the entire supervisor —
            # hung warnings included — to a no-op. Which is the real reason
            # nobody ever caught the orphan in the act.
            try:
                # OFF THE LOOP, under the engine's connection lock: the text is
                # the same on every firing, so this is one of the statements two
                # threads can be handed the same prepared copy of. Both halves
                # matter — the lock makes it safe, the thread keeps the loop from
                # ever waiting for it (`_claimed_step_row`).
                row = await asyncio.to_thread(_claimed_step_row, sf, run_id)
            except Exception as e:
                logger.warning("hung-claim scan failed for run %s: %s", run_id, e)
                continue
            if not row:
                continue

            # Look up the step node's configured timeout as the baseline
            window_s = 600  # default fallback
            try:
                resolver = await asyncio.to_thread(
                    sf._get_resolver_for_run, run_id)
                node = resolver.get_node(row["step_id"])
                if node and node.timeout_seconds > 0:
                    window_s = node.timeout_seconds
            except Exception:
                pass

            warn_threshold_s = window_s * _HUNG_WARN_MULTIPLIER

            # Compute claim duration from the ISO 8601 claimed_at timestamp
            try:
                claimed_at_dt = _dt.datetime.strptime(
                    row["claimed_at"], "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=_dt.timezone.utc)
                now_dt = _dt.datetime.now(_dt.timezone.utc)
                duration_s = (now_dt - claimed_at_dt).total_seconds()
            except Exception:
                continue

            if duration_s <= warn_threshold_s:
                continue

            # Rate-limit: don't repeat the same warning too often
            warn_key = (run_id, row["step_id"], row["step_instance_id"])
            now = _time.time()
            last_warn = _hung_warnings.get(warn_key, 0)
            if now - last_warn < _HUNG_WARNING_COOLDOWN:
                continue
            _hung_warnings[warn_key] = now

            # Garbage-collect stale entries from _hung_warnings occasioanlly
            if len(_hung_warnings) > 200:
                cutoff = now - 3600
                for k in list(_hung_warnings):
                    if _hung_warnings[k] < cutoff:
                        del _hung_warnings[k]

            duration_min = duration_s / 60.0
            # A heartbeat only proves the PROCESS is alive; the stream tick
            # (core/llm_liveness, fed by AIGateway's streaming transport)
            # proves the LLM CALL is producing bytes. With it this warning can
            # finally say which of "long generation" and "no generation" it is
            # looking at — the 2026-08-27 trickle hang printed "slow, not
            # dead" for 35 minutes because it could not tell.
            llm_line = "No LLM stream tick on record for this step."
            try:
                from core.ai_router import AIGateway
                from core.llm_liveness import last_progress
                tick = last_progress(run_id)
                if tick and tick.get("step_id") == row["step_id"]:
                    age = now - tick["at"]
                    if age < 60:
                        llm_line = (f"LLM is streaming (chars={tick['chars']}, "
                                    f"last chunk {age:.0f}s ago) — long "
                                    f"generation, not stuck.")
                    else:
                        llm_line = (f"No LLM chunk for {age / 60:.1f} min "
                                    f"(stalled at chars={tick['chars']}) — if "
                                    f"a call is still open, the wall cap "
                                    f"abandons it at "
                                    f"{AIGateway._WALL_CAP_S:.0f}s.")
            except Exception:
                pass
            logger.warning(
                f"Step may be hung: project={project_id} step={row['step_id']} "
                f"claimed for {duration_min:.0f} min "
                f"(threshold: {warn_threshold_s}s = {window_s}s timeout "
                f"× {_HUNG_WARN_MULTIPLIER}). "
                f"Still heartbeating, so the reaper leaves it alone. {llm_line}"
            )

            # Publish event for TUI / API consumers
            try:
                eb = _get_event_bus()
                eb.publish("step_hung_warning", {
                    "project_id": project_id,
                    "run_id": run_id,
                    "step_id": row["step_id"],
                    "step_instance_id": row["step_instance_id"],
                    "claimed_at": row["claimed_at"],
                    "duration_s": round(duration_s, 1),
                    "timeout_seconds": window_s,
                    "warn_threshold_s": warn_threshold_s,
                })
            except Exception:
                pass

    except Exception:
        pass  # Never let hung detection itself break the scheduler


async def _execute_skillflow_tick(project_id: str, loop):
    """Advance the skillflow pipeline for one project by one step.

    Serializes the real tick under a per-project threading.Lock so the interval
    job, the wake-on-confirm date job, and any thread-pool re-entry can never
    advance the same run concurrently (which double-executed steps → version
    conflicts, concurrent run_tests, deadlocks). Non-blocking acquire: if a tick
    for this project is already in flight (on the loop OR a worker thread), skip.
    """
    lock = _get_tick_lock(project_id)
    if not lock.acquire(blocking=False):
        tick_log(project_id, "locked")      # a tick for this project is in flight
        return
    try:
        await _run_skillflow_tick(project_id, loop)
    finally:
        lock.release()


def _parked_checkpoint(sf, run_id: str) -> dict | None:
    """The checkpoint a PAUSED run is waiting on, or None if the run is not parked.

    ONLY THE RUN ROW DECIDES, and it decides on the literal `status == "paused"`
    that the engine writes into `skillflow_runs.status` (`sf.get_run`, the
    skillflow store) in the same statement that bumps `updated_at`.

    `"checkpoint:<label>"` MUST NOT be consulted here, and the two stores are
    easy to confuse: that spelling is AItelier's PROJECT mirror, written below in
    `_sync_project_status_to_db` (`status = f"checkpoint:{label}"`, from the
    completed step whose node is the checkpoint) into the `runs` row of
    aitelier.db — keyed by PROJECT id, never by run id. It exists to tell the UI
    which checkpoint a project waits on; nothing writes it into a skillflow run
    row, so treating it as a park here would invent a producer and would report
    a pause for a run whose own row says something else.

    The status is asked FIRST, and only `"paused"` counts: a run that is not
    parked must fall through to the ordinary tick untouched, because that path
    is where a run whose recorded worktree is gone is supposed to fail closed
    (`core/run_isolation.resolve_for_resolver` refuses to substitute the shared
    checkout, and refusing is the whole point of the module). A run row carrying
    any other string — including the project mirror's — is therefore NOT parked,
    and takes that fail-closed path.

    Everything else in the returned dict is decoration on the tick-log line —
    which step, its label, since when — and every piece of it is best-effort: a
    failure to read the label must never turn a parked tick back into a raising
    one, and a pause stated without its label is still a stated pause.

    The step is inferred the way `api/meta_routers.get_pending_checkpoint`
    infers it — the most recent COMPLETED step whose node is a checkpoint —
    because `current_node` is the step AFTER the checkpoint and is NULL
    whenever a reaped claim or a restart cleared it. `updated_at` is the pause
    moment: skillflow bumps it in the same statement that sets status='paused'.
    """
    try:
        run = sf.get_run(run_id) or {}
    except Exception:
        return None
    if run.get("status") != "paused":
        return None
    waiter = {"step": "", "label": "", "since": run.get("updated_at") or ""}
    try:
        resolver = sf._get_resolver_for_run(run_id)
        for s in reversed(sf.get_steps(run_id) or []):
            if s.get("status") != "completed":
                continue
            node = resolver.get_node(s["step_id"]) if resolver else None
            if node and getattr(node, "checkpoint", False):
                waiter["step"] = s["step_id"]
                waiter["label"] = node.checkpoint_label or s["step_id"]
                break
    except Exception:
        pass          # a pause named by its timestamp beats no line at all
    return waiter


#: Messages that mean "another thread was inside the same SQLite connection",
#: not "this graph is broken". The busy/lock side of the same accident arrives
#: as an `OperationalError`; CPython renders SQLITE_MISUSE as an
#: `InterfaceError` carrying "bad parameter or other API misuse". Matched by
#: TEXT only, never by exception type: `sqlite3.InterfaceError` is ALSO what a
#: PERMANENT defect arrives as — "Error binding parameter 0 - probably
#: unsupported type." — and the tick's retryable arm writes no run status, so a
#: project whose payload cannot be bound would be retried on every poll forever
#: and never reach a terminal state (review of 709790239b).
_TRANSIENT_RUN_START_MARKERS = (
    "database is locked",
    "database table is locked",
    "database is busy",
    "sqlite_misuse",
    "bad parameter or other api misuse",
)


def _is_transient_run_start_error(exc: BaseException) -> bool:
    """Is this run-start failure a concurrency accident rather than a defect?

    The question decides whether the tick records a TERMINAL project status or
    a retryable observation (see the handler in `_run_skillflow_tick`). What
    makes an error transient here is that the same call succeeds on the next
    tick with nothing changed, because the collision — not the graph — was the
    cause. Measured on the shared SkillFlow connection, 2026-11-18:

      * `sqlite3.InterfaceError: bad parameter or other API misuse` — CPython's
        rendering of SQLITE_MISUSE, produced when two threads are handed the
        same prepared statement out of the connection's SQL-text statement
        cache. Recognised by that MESSAGE, not by its type. `InterfaceError` is
        a grab bag: the same class also carries "Error binding parameter 0 -
        probably unsupported type.", which no retry can fix, and the retryable
        arm deliberately writes neither a run status nor a counter — so a type
        match would leave such a project retried on every poll forever,
        terminal never. Both sides are pinned in
        `tests/unit/test_scheduler_skillflow_connection_lock.py`.
      * `database is locked` / `database table is locked` / `database is busy` —
        WAL + `busy_timeout=5000` contention that outlived the timeout.

    A UNIQUE constraint, a missing config, an isolation refusal or an unbindable
    binding keeps its terminal status: those fail identically on every retry,
    and the terminal arm exists so a user sees the reason instead of a project
    that never moves.
    """
    message = " ".join(str(exc).lower().split())
    return any(marker in message for marker in _TRANSIENT_RUN_START_MARKERS)


#: How long a tick that was cancelled while its claim was still in flight waits
#: for the worker thread to publish the claim token before it stops waiting.
#:
#: A bound is mandatory here: this code runs in a task that is ALREADY
#: cancelled, so an unbounded wait is a shutdown that never finishes. It is
#: generous because what it waits for is a synchronous SQLite claim (normally
#: milliseconds); the only way it takes longer is the engine's global lock held
#: by another thread across a long engine call. Giving up does not strand the
#: claim by itself — the worker hands it back once it sees that nobody is
#: waiting for the token any more (`_run_skillflow_tick`'s `abandoned` flag) —
#: so this bound decides WHO performs the handback, not WHETHER it happens.
_CLAIM_CANCEL_HANDOVER_S = 5.0

#: Reachable logger for code that cannot say `logging.getLogger(...)`: several
#: arms of `_run_skillflow_tick` do a LOCAL `import logging`, which makes
#: `logging` a local name for that whole function.
_scheduler_log = logging.getLogger("aitelier.scheduler")


def _consume_future_exception(future) -> None:
    """Take a discarded future's exception so asyncio does not log it.

    A claim future the cancelled tick stopped waiting for is still owned by the
    executor thread; when it finishes nobody reads its result. Retrieving the
    exception here keeps asyncio from reporting "Task exception was never
    retrieved" for a claim that was already given up on.
    """
    if future.cancelled():
        return
    try:
        future.exception()
    except BaseException:                                        # noqa: BLE001
        pass


async def _wait_for_claim_handover(future, handover: dict,
                                   budget_s: float = _CLAIM_CANCEL_HANDOVER_S):
    """Wait, BOUNDED, for the claim token the worker thread publishes.

    Called only from the `except asyncio.CancelledError` arm around the claim,
    i.e. from a task that is already being cancelled. Awaiting there is allowed
    — the cancellation was delivered and consumed — but a SECOND cancellation
    can land in this very await, and it must not tear down the handback that is
    the whole point of the arm. So a re-cancellation loses only that one
    `asyncio.wait`, and the loop keeps waiting: no cancellation reaches the
    worker thread, and the token it publishes is the only thing that can hand
    this claim back.

    Terminates on the token, on the worker finishing, or on the deadline —
    whichever comes first. Never unbounded.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_s
    while handover.get("claimed") is None and not future.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait({future}, timeout=remaining)
        except asyncio.CancelledError:
            # A second cancellation, in the middle of handing a claim back.
            # The worker thread is unaffected by it and this coroutine is
            # already unwinding, so keep the purpose and drop only this wait.
            continue
    token = handover.get("claimed")
    if token is None and future.done() and not future.cancelled():
        # The claim raised (or found nothing claimable): nothing was committed,
        # so there is no claim to hand back. Retrieve the exception here so it
        # is neither reported as never retrieved nor lost: the caller logs it.
        try:
            handover["claim_error"] = repr(future.exception())
        except BaseException:                                    # noqa: BLE001
            pass
    return token


async def _run_skillflow_tick(project_id: str, loop):
    """Advance the skillflow pipeline for one project by one step."""
    held = _quota_hold_remaining()
    if held > 0:
        # Before the run is even resolved: claiming a step we cannot execute is
        # what spends the retry budget, so the cheapest correct move is not to
        # claim. The project stays active and is re-picked normally afterwards.
        tick_log(project_id, "quota_hold", remaining=f"{held:.0f}s",
                 reason=_QUOTA_HOLD_REASON[:120])
        return
    sf = get_skillflow()
    try:
        # OFF THE EVENT LOOP. Every read in this prologue is synchronous SQLite —
        # `db.get_project` (the dump's `scheduler.py:467 → db_manager.py:877`),
        # skillflow's own `skillflow_runs` lookup, and the guards' queries — and
        # `tick_log`/`get_or_create_run`/`ensure_for_run` behind them are plain
        # blocking calls. On the loop thread that silence is the WHOLE server:
        # HTTP requests, SSE and /health all wait for the query. The watchdog
        # 4 of its 20 dumps of 2026-11-17 name `_get_or_create_skillflow_run`
        # here (3 of them with `db_manager.py:877 get_project` beneath it), and 6
        # more name `poll_and_execute` → `db.get_active_projects` → `list_runs`.
        #
        # Thread affinity: `DBManager.get_connection` opens a FRESH connection
        # per operation and decides `check_same_thread` by asking whether the
        # CALLER runs a loop (`core.off_loop_sqlite.on_event_loop`), so a call
        # made here opens, uses and closes its connection on one worker thread —
        # no connection is shared across threads, and this is strictly safer
        # than the loop-thread open that needed `check_same_thread=False` in
        # order to hand its close to the closer thread. skillflow's connection is
        # already `check_same_thread=False` and guarded by its own lock, which is
        # the same boundary `_advance_off_the_loop` has used for agent steps all
        # along (sqlite3.threadsafety == 3 here, so the module serializes).
        #
        # The same rule applies to EVERY direct engine call in the rest of this
        # function (`gate_deferral.observe_run`, `trace_query`, `fail_run`,
        # `_get_resolver_for_run`, `get_run`, `claim_next_step`, `confirm_step`,
        # `fail_step`): each one takes the engine's global lock
        # (`skillflow/core.py:662 _ro` -> `with self._lock:`), and a worker
        # thread holds that lock for the whole of ITS engine call, so calling it
        # here parks the loop thread in an un-timed wait. That is the
        # 2026-11-18 outage (see `_check_hung_claims`'s docstring): the loop
        # served nothing for minutes while `_check_hung_claims` waited in that
        # lock.
        #
        # ONE SITE IS STILL ON THE LOOP, and the reason it used to give is
        # measured FALSE: `release_claim_on_cancel` in the `CancelledError` arm
        # below was defended with "an await there would be re-cancelled before it
        # could hand the claim back". Measured 2026-11-18 (this arm awaiting
        # `asyncio.to_thread` beside a 0.4 s release, cancelled once and twice):
        # a re-cancelled await loses only the AWAIT — the thread still ran the
        # release to completion and handed the claim back in BOTH cases
        # ("arm await was RE-CANCELLED", then "release-finished(thread)"), so the
        # sentence justified nothing. The site stays on the loop as a KNOWN
        # BOUNDARY, not as a claim: it runs only while this task is already being
        # cancelled, and offloading it owes its own witness (a tick cancelled
        # while a worker holds the engine lock). It is the one on-loop engine
        # call left in this function; every other one is a thread hop.
        run_id = await asyncio.to_thread(_get_or_create_skillflow_run, project_id)
    except Exception as e:
        import logging
        if _is_transient_run_start_error(e):
            # A CONCURRENCY accident is not a verdict on the project. Measured
            # 2026-11-18 (issue iss-c79deaa9f8a84ad5): two ticks for two free
            # projects reached the shared SkillFlow connection at the same
            # instant, CPython's statement cache handed both threads the same
            # prepared statement, and SQLITE_MISUSE surfaced here as
            # `InterfaceError: bad parameter or other API misuse`. Writing
            # `failed:could not start run — …` for that made the next tick treat
            # a perfectly healthy project as terminal: the ONLY cure was a manual
            # retry, and `get_next_active_project` stopped picking it. The same
            # tick succeeds moments later, so record a retryable observation and
            # leave the run to be started again — no status write, no terminal
            # arm. The terminal arm below keeps the deterministic create_run
            # defects it was added for (a UNIQUE constraint on
            # skillflow_edge_counts, a missing config, an isolation refusal).
            logging.getLogger("aitelier.scheduler").warning(
                "transient run-start failure for %s (retryable, no terminal "
                "status written): %s", project_id, e)
            tick_log(project_id, "tick_error", op="run_start", retryable=True,
                     error=str(e)[:160])
            return
        # A run that dies inside create_run has no run row, so no trace and no
        # failed status to enrich — the project just sits at 'planning' forever
        # while every tick re-raises into APScheduler, and the only record is a
        # container log line. (A config with two max_loop edges on one (from, to)
        # pair does exactly this: UNIQUE constraint on skillflow_edge_counts.)
        # Write a terminal status so the user sees the reason and the project
        # stops being re-picked by get_next_active_project's planning guard.
        logging.getLogger("aitelier.scheduler").error(
            f"could not start a skillflow run for {project_id}: {e}", exc_info=True)
        try:
            db.update_project(project_id,
                              status=f"failed:could not start run — {e}"[:160])
        except Exception:
            pass    # a DB write failure here must not mask the original error
        tick_log(project_id, "run_start_failed", error=str(e)[:160])
        return
    if not run_id:
        # Self-heal stuck task states when the DPE run is terminal.
        # _sync_project_status_to_db marks running tasks as completed/failed
        # and bumps updated_at so the project no longer starves active
        # projects in get_next_active_project's ORDER BY updated_at ASC.
        await _sync_status_off_the_loop(project_id)
        # Was the one tick outcome with no log line. A project that
        # get_next_active_project keeps handing us while this returns None reads
        # exactly like an idle scheduler — which is how a stalled run hid behind
        # "nothing to do" for 20 minutes.
        tick_log(project_id, "no_run")
        return

    # Don't re-enter a run that's actively executing (in-flight guard).
    # Concurrent ticks for one project are prevented by the per-project lock
    # (taken at dispatch in `poll_and_execute`, or by `_execute_skillflow_tick`).
    # This is a safety net for edge cases.
    #
    # Off the loop, like the two reads around it: it is a `skillflow_steps`
    # query, a `/proc` probe of the claim's owner and a resolver lookup, and the
    # loop-stack dumps of 2026-11-17 name exactly this run of reads on the
    # watched-loop thread (`_get_or_create_skillflow_run` → `db.get_project`,
    # then `_parked_checkpoint` → `sf.get_steps`). See
    # `_get_or_create_skillflow_run`'s call site for the rule and the engine's
    # own connection settings that make it safe.
    if await asyncio.to_thread(_has_active_claim, sf, run_id):
        tick_log(project_id, "active_claim", run=run_id[:8])
        return

    # A run parked at a human checkpoint has nothing for this tick to advance,
    # and advancing it anyway is not harmless: skillflow resolves the run's code
    # path on the way, and for a run whose recorded worktree is gone that
    # resolution raises by design (core/run_isolation.resolve_for_resolver will
    # not substitute the shared checkout). The exception escaped the WHOLE tick
    # into `_on_detached_tick_done`'s `tick_error`, so every poll wrote, per
    # parked project:
    #
    #   2026-11-06T22:29:53Z project=sg-0bfccd9c… outcome=tick_error
    #     error=run c5d7fc06-… is recorded as worktree in '…/worktrees/…' …
    #
    # — two lines every ~5 s for two runs paused at a checkpoint since
    # 2026-10-31 whose worktrees had since been reaped, which buried the rest of
    # this log. So state the pause that is being waited on and resolve nothing.
    # `tick_log` already coalesces `terminal status=paused` PER PROJECT over an
    # unchanged pause, so an unchanging checkpoint costs one line a minute
    # instead of twelve a minute; any change in run/step/label/since emits at
    # once, and any other outcome clears the entry.
    #
    # Nothing above this point resolves a code path, and a run that is NOT
    # parked does not reach this branch at all: it advances, the resolver still
    # raises for it, and that failure still lands on the tick surface
    # (`outcome=tick_error`) where it is actionable. This reports a wait; it
    # does not forgive a broken tree.
    # Off the loop: `_parked_checkpoint` reads the run row and then EVERY step
    # instance of the run (`sf.get_steps`), which is where the watchdog caught
    # the loop silent for seconds (`scheduler.py:1204 _parked_checkpoint` →
    # `skillflow/core.py:1883 get_steps` in 4 of the 20 dumps of 2026-11-17).
    # It is a pure read whose result decides nothing but which line this tick
    # logs, so the thread it runs on changes nothing else.
    parked = await asyncio.to_thread(_parked_checkpoint, sf, run_id)
    if parked is not None:
        tick_log(project_id, "terminal", run=run_id[:8], status="paused",
                 step=parked["step"] or None,
                 waits=parked["label"] or None,
                 since=parked["since"] or None)
        return

    # An absence must never be charged to the implementer. `observe_run` reads
    # the gate's own recorded verdict for this run: while that verdict is
    # "no verdict at all" the tick spends nothing and ends nothing; once the
    # absence has outlived the wall-clock ceiling for one episode the run ends
    # NAMING THE ABSENCE (`gate did not run: no verdict was measured`) and
    # never as a code failure. See core/gate_deferral.py for why the wall clock
    # bound and the accounting rule are not in conflict.
    deferral = await asyncio.to_thread(gate_deferral.observe_run, sf, run_id)
    if deferral["state"] == "silent":
        tick_log(project_id, "gate_deferral_hold", run=run_id[:8],
                 gate=deferral.get("gate") or "",
                 remaining=f"{deferral['remaining']:.0f}s")
        return
    if deferral["state"] == "expired":
        await asyncio.to_thread(sf.fail_run, run_id, deferral["reason"])
        gate_deferral.LEDGER.clear(run_id)
        await _sync_status_off_the_loop(project_id)
        tick_log(project_id, "gate_absence_terminal", run=run_id[:8],
                 reason=deferral["reason"])
        return
    if deferral["state"] == "due":
        # The wait for the last silent report is over: advancing re-runs the
        # gate step alone to re-acquire the verdict. Nothing else is claimed.
        tick_log(project_id, "gate_deferral_reacquire", run=run_id[:8],
                 gate=deferral.get("gate") or "")

    # NB-1 safety valve: bound any runaway loop regardless of root cause. If a run
    # has executed an unreasonable number of steps (e.g. a chronically-failing
    # verify gate cycling t_plan -> t_impl forever), fail the run cleanly instead
    # of hanging the scheduler indefinitely. A normal multi-task DPE run uses well
    # under this many step executions.
    #
    # Count step *executions* (claim events from the durable trace), NOT step
    # rows: an in-place loop re-claims the SAME rows hundreds of times (a tool
    # gate that never passes pushed 5_review to 479 claims while only ~27 rows
    # existed), so a row-count guard never trips on exactly the loop it's meant
    # to catch.
    try:
        rows = await asyncio.to_thread(
            sf.trace_query, run_id,
            "SELECT COUNT(*) FROM skillflow_trace "
            "WHERE run_id = ? AND event = 'claimed'",
            (run_id,))
        n_exec = rows[0][0] if rows else 0
        if n_exec > _MAX_STEPS_PER_RUN:
            await asyncio.to_thread(
                sf.fail_run, run_id,
                f"Aborted: exceeded {_MAX_STEPS_PER_RUN} step "
                f"executions ({n_exec}) — likely a non-converging "
                f"loop (e.g. a verify gate that never passes).")
            await _sync_status_off_the_loop(project_id)
            return
        # …and bound re-execution of a SINGLE step instance, which trips far
        # earlier and on a sharper signal. A legitimate loop opens a NEW instance
        # row per iteration (a 15-task run claims t_impl 15 times across 15 rows);
        # re-claiming ONE instance only happens when something reset a completed
        # row back to pending. In-framework that is bounded (validation/fail_step
        # retries stop at max_retries=3); out-of-framework it is not — a resume
        # (reactivate_run, reject_checkpoint) recycles the row with no counter at
        # all. That is the shape all three of today's spins share: a TERMINAL
        # condition the host kept treating as retryable. On the benchmark's
        # arxiv-mcp-server task, 5_review's instance 256 was claimed 227 times
        # while every other instance in the run was claimed exactly once, and the
        # whole-run valve above finished 1 claim short of firing (301 vs 300)
        # when the 3-hour wall clock killed the task.
        inst = await asyncio.to_thread(
            sf.trace_query, run_id,
            "SELECT step_id, step_instance_id, COUNT(*) FROM skillflow_trace "
            "WHERE run_id = ? AND event = 'claimed' "
            "AND step_instance_id IS NOT NULL "
            "GROUP BY step_instance_id ORDER BY 3 DESC LIMIT 1",
            (run_id,))
        if inst and gate_deferral.guard_per_instance_valve(
                inst[0][2], run_id, max_claims=_MAX_CLAIMS_PER_INSTANCE):
            await asyncio.to_thread(
                sf.fail_run, run_id,
                f"Aborted: step '{inst[0][0]}' (instance {inst[0][1]}) was "
                f"re-executed {inst[0][2]} times without the run advancing "
                f"— a terminal state is being resumed instead of ending.")
            await _sync_status_off_the_loop(project_id)
            return
    except Exception:
        pass  # never let the guard itself break a tick

    # Phase A: Resolve next step
    next_node = await _advance_off_the_loop(sf, run_id, project_id)

    # Drain consecutive inline tool steps. advance_run() executes ONE inline tool
    # per call (framework mode) and returns the FOLLOWING node; when two tool
    # steps are adjacent (e.g. 5_test → 5_compile) that returned node is itself an
    # inline tool. Claiming a tool step would hand it to the agent runner, which
    # has no agent_config → "Agent config '' not found". skillflow's design is for
    # the host to re-enter advance_run so the fast-path executes it (see core.py
    # tool fast-path), so re-advance until the next node is not an inline tool.
    try:
        _resolver = await asyncio.to_thread(sf._get_resolver_for_run, run_id)
        _drain = 0
        while next_node is not None and _drain < 20 and _resolver.is_tool(next_node):
            next_node = await _advance_off_the_loop(sf, run_id, project_id)
            _drain += 1
    except Exception:
        pass

    if next_node is None:
        run = await asyncio.to_thread(sf.get_run, run_id)
        if run["status"] in ("paused", "completed", "failed"):
            # Handle terminal states.
            # Carry error_reason on a FAILED run. advance_run() ends a routing
            # dead end by failing the run in-DB ("No matching transition from
            # 't_impl_review' with flags {}") rather than raising, so this branch
            # is the only tick surface that sees it — and logging just
            # `status=failed` sent the operator of the 104-task sweep to sqlite
            # to find out why one project stopped.
            tick_log(project_id, "terminal", run=run_id[:8], status=run["status"],
                     reason=(run.get("error_reason") or "")[:200]
                     if run["status"] == "failed" else None)
            # skillflow notification bus emits checkpoint_paused / run_completed /
            # run_failed; we just sync the AItelier DB status.
            await _sync_status_off_the_loop(project_id)
            # A direct-mode run holds its checkout until it is over AND quiet.
            # This is the completion/failure path; cancel goes through stop_run
            # (butler + MCP) and a crash is caught by startup reconciliation.
            # The reconciler verifies both conditions itself and retains on any
            # doubt, so calling it here cannot release early.
            await asyncio.to_thread(_reconcile_lease, project_id, run_id)
            return

        # NOT terminal: advance_run produced no next node while the run is still
        # RUNNING. That is not an ending, it is a WEDGE — and it used to return
        # here, logging `terminal`, which is the one word that makes an operator
        # stop looking. A wedged project then reads exactly like a finished one.
        #
        # It does NOT block the other projects: `poll_and_execute` has advanced
        # up to MAX_CONCURRENT_PROJECTS of them concurrently since 933b083
        # (2026-08-25, four days before the incident below), and a wedged project
        # returns from its tick immediately, so it holds no slot. The cost is
        # entirely that the log said `terminal` about a run that was still going.
        #
        # Live, jinyong-camera 2026-08-29: the run sat at `5_review` for three
        # hours emitting `outcome=terminal status=running` every 5 s — 200
        # identical lines. The step was claimable the whole time: calling
        # `sf.claim_next_step(run_id)` by hand returned a ClaimedStep for
        # `5_review` immediately. Only advance_run had nothing to say, because
        # the node already had a completed step row from an earlier goal-loop
        # iteration and no new instance had been opened for this pass.
        #
        # So do not return on advance's silence alone. Fall through to Phase B
        # and ASK: if a step is claimable, claiming it is exactly right and the
        # run un-wedges itself; if it is not, Phase B's own branches
        # (`no_claim` / `claim_failed` / `claim_terminal`) say so with a reason,
        # which is strictly more than this branch could.
        tick_log(project_id, "wedged", run=run_id[:8], status=run["status"],
                 node=run.get("current_node"))

    # Phase B: Claim.  A transient database/CAS contention gets a real
    # backoff instead of another call five seconds later.  This state is
    # deliberately process-local: contention is transient; deterministic
    # precondition accounting below is durable.
    retry_key = (id(sf), run_id)
    retry_at = _claim_retry_after.get(retry_key, 0.0)
    now = _time.monotonic()
    if retry_at > now:
        tick_log(project_id, "claim_backoff", run=run_id[:8],
                 remaining=f"{retry_at - now:.1f}s")
        return
    _claim_retry_after.pop(retry_key, None)

    # The claim runs on a WORKER THREAD (it takes the engine's global lock, so
    # it must not sit on the loop — see the thread-affinity note above
    # `_get_or_create_skillflow_run`). That hop is a cancellation window the
    # handback arms further down cannot cover (iss-46fde53a9f2d4211): the engine
    # COMMITS the claim in the thread, and this coroutine only binds the token
    # when the hop resolves back onto the loop. A cancellation delivered at that
    # await — `AsyncIOScheduler.shutdown` defers its own event through
    # `call_soon_threadsafe`, so it can win the race against this tick's own
    # resumption — unwinds this frame before the token ever existed in it. The
    # `except asyncio.CancelledError` around `runner.execute` is never reached,
    # so the row stays `claimed` with `release_count 0`; nothing recovers it,
    # because the stale-claim reaper refuses a claim whose owner PROCESS is
    # alive — and here the owner is this server. Measured 2026-11-19 in
    # attempt-33c8aeaeb14b479ab7574a6a01dc55af: on the losing side of a
    # 0.2-0.4 ms margin the claim was stranded for good, and a deterministic
    # probe that parks the worker after its commit reproduced the same row.
    #
    # So the token is captured OUTSIDE this coroutine's frame, where no
    # cancellation can reach it: the worker function publishes it from the
    # THREAD, the instant the engine returns. The arm below can then hand the
    # claim back even when this tick never held it.
    _claim_handover: dict = {}

    def _claim_in_thread():
        token = sf.claim_next_step(run_id)
        _claim_handover["claimed"] = token
        # The tick stopped waiting for this token (the arm below is bounded).
        # The claim it names is committed and belongs to nobody, so hand it back
        # HERE: this thread is the last holder, and finishing the handback from
        # a task that is already unwinding is exactly what cannot be relied on.
        # A second release of the same token is a no-op in the engine — the row
        # is no longer `claimed`, so it cannot double-count.
        if _claim_handover.get("abandoned"):
            from core.run_driver import release_claim_on_cancel
            release_claim_on_cancel(sf, token)
        return token

    claim_future = asyncio.ensure_future(asyncio.to_thread(_claim_in_thread))
    try:
        # Shielded: a cancellation delivered here must not cancel the claim's
        # own future, because the arm below has to be able to observe it.
        claimed = await asyncio.shield(claim_future)
    except asyncio.CancelledError:
        # A cancellation in the claim's own commit window. Whatever the row
        # says, this tick will never execute the step, so a committed claim is
        # an orphan unless it is handed back from here.
        claimed_in_window = _claim_handover.get("claimed")
        if claimed_in_window is None:
            claimed_in_window = await _wait_for_claim_handover(
                claim_future, _claim_handover)
        if claimed_in_window is None:
            # Nothing committed YET. Flag that nobody is waiting for the token
            # any more and look once more: of the two orderings — this arm
            # flags then reads, the worker publishes then checks — at least one
            # side sees the other, so a claim that commits moments later is
            # still handed back (by the worker) instead of being stranded.
            _claim_handover["abandoned"] = True
            claimed_in_window = _claim_handover.get("claimed")
        if claimed_in_window is not None:
            from core.run_driver import release_claim_on_cancel
            release_claim_on_cancel(sf, claimed_in_window)
            _scheduler_log.info(
                "claim handed back after a cancellation in its commit window: "
                "project=%s run=%s step=%s", project_id, run_id[:8],
                getattr(claimed_in_window, "step_id", "?"))
        else:
            # Nothing was committed and the worker owns any later handback. Say
            # so instead of swallowing the cancellation: this line is the only
            # trace of a window that ran out of budget.
            claim_future.add_done_callback(_consume_future_exception)
            _scheduler_log.warning(
                "tick cancelled while its claim was in flight; no claim token "
                "appeared within %gs (claim=%s), so any claim this worker "
                "commits is handed back by the worker itself: project=%s "
                "run=%s", _CLAIM_CANCEL_HANDOVER_S,
                _claim_handover.get("claim_error") or "still running",
                project_id, run_id[:8])
        raise
    except RequiredContextMissing as e:
        # TERMINAL, not retryable. claim_next_step resolves the same node's
        # context every tick, and the only thing that would ever write the
        # missing file is a step this run will never reach — so the next tick
        # raises the identical error, forever. That is the 47-minute running:1
        # wedge: a dpe_default run started without its meta_conversation
        # predecessor, missing `finalize`, re-claiming every tick with nobody
        # watching. Fail the run so the reason reaches the dashboard and the
        # project stops being re-picked.
        await asyncio.to_thread(
            _record_tick_error, sf, run_id, project_id, e, "claim_failed")
        try:
            await asyncio.to_thread(
                sf.fail_run, run_id, f"Missing required input: {e}")
        except Exception:
            pass    # a fail_run failure must not mask the original error
        await _sync_status_off_the_loop(project_id)
        tick_log(project_id, "claim_terminal", run=run_id[:8], error=str(e)[:160])
        return
    except RuntimeError as e:
        # claim_next_step has not handed work to an agent yet.  Keep this on a
        # claim-precondition surface: calling it an agent/output failure sends
        # recovery to the wrong owner and hides the still-retained worktree.
        if _is_transient_claim_contention(e):
            await asyncio.to_thread(
                _record_tick_error, sf, run_id, project_id, e,
                "claim_contention")
            _claim_retry_after[retry_key] = (
                _time.monotonic() + _CLAIM_CONTENTION_BACKOFF_S)
            tick_log(project_id, "claim_contention", run=run_id[:8],
                     retry_in=f"{_CLAIM_CONTENTION_BACKOFF_S:.1f}s",
                     error=str(e)[:160])
        else:
            settled, count = await asyncio.to_thread(
                _record_and_settle_claim_precondition,
                sf, run_id, project_id, e)
            tick_log(project_id,
                     "claim_precondition_terminal" if settled
                     else "claim_precondition_retry",
                     run=run_id[:8], count=count, error=str(e)[:160])
        await _sync_status_off_the_loop(project_id)
        return
    except Exception as e:
        # Non-RuntimeError claim failures retain the historical retry behavior,
        # but stay visible. RequiredContextMissing is handled terminally above.
        await asyncio.to_thread(
            _record_tick_error, sf, run_id, project_id, e, "claim_failed")
        await _sync_status_off_the_loop(project_id)
        tick_log(project_id, "claim_failed", run=run_id[:8], error=str(e)[:160])
        return
    if claimed is None:
        # Off the loop: `_record_unclaimable_successor` is a synchronous helper
        # that reads the run row, the pinned resolver and two `sf._ro()` blocks
        # — every one of them takes the engine's global lock — and `claimed is
        # None` is the common "nothing ready yet" path, so on the loop it would
        # freeze the server on every idle tick, not only on a wedge.
        recovery = await asyncio.to_thread(
            _record_unclaimable_successor, sf, run_id, project_id)
        if recovery is not None:
            tick_log(project_id,
                     "successor_claim_terminal" if recovery["failed"]
                     else "successor_recovery_required",
                     run=run_id[:8], node=recovery["successor"],
                     predecessor=recovery["predecessor"],
                     reason=recovery["reason"][:200])
            await _sync_status_off_the_loop(project_id)
            return
        tick_log(project_id, "no_claim", run=run_id[:8],
                 node=next_node if next_node is not None
                 else (await asyncio.to_thread(sf.get_run, run_id)
                       or {}).get("current_node"))
        await _sync_status_off_the_loop(project_id)
        return

    # Phase C+D: Execute
    from aitelier.runner import AgentStepRunner
    from core.dpe_pipeline import PipelineEngine, MaxRetriesExceeded

    runner = AgentStepRunner(
        db_manager=db,
        workspace_manager=ws,
        agent_factory=None,  # PipelineEngine creates its own
        prompt_assembler=None,
        event_bus=_get_event_bus(),
    )

    _t0 = _time.time()
    # TWO facts the log used to collapse into one word. `_confirm_returned` =
    # `confirm_step` came back without raising. It is not "the work was
    # accepted", and the field is named for what is actually observed rather
    # than for what a reader would like it to mean.
    #
    # A normal return is NOT acceptance, and that is not a corner case:
    # `confirm_step` returns normally after an output-schema failure, after a
    # `validation:` retry, after a lifecycle-hook retry and after a lifecycle
    # failure — none of which reach the completion UPDATE. The step goes back to
    # `pending` and will be re-run, and the old `confirmed=True` said the
    # opposite. Establishing acceptance from here would mean re-reading the step
    # row, i.e. asking skillflow a question it has no API for; naming the
    # observed fact honestly is the smaller and truer change.
    _confirm_returned = False
    _fenced = False
    try:
        result = await runner.execute(claimed)
        await asyncio.to_thread(sf.confirm_step, claimed.token, result)
        _confirm_returned = True

        # Sync task manifest to DB when the PM step or its review completes.
        # FW-2: also sync on "3" so a re-run (3_review reject → 3) refreshes the
        # DB even if the new manifest is produced before the next 3_review.
        if claimed.step_id in ("3", "3_review"):
            _sync_task_manifest_to_db(project_id)
    except TerminalRunFenced as e:
        _fenced = True
        # The run was stopped while this step was executing. skillflow refused
        # the delivery before any lifecycle hook, so nothing was promoted and
        # nothing was committed — there is no failure to record, and recording
        # one would only re-open the claim `fail_run` just closed (which is why
        # `fail_step` no-ops on a terminal run too). Say what happened; the run
        # is already terminal and `_sync_project_status_to_db` below carries it.
        tick_log(project_id, "cancelled_mid_step", run=run_id[:8],
                 step=claimed.step_id, elapsed=f"{_time.time() - _t0:.1f}s",
                 reason=str(e)[:160])
    except MaxRetriesExceeded as e:
        await asyncio.to_thread(
            sf.fail_step, claimed.token, str(e), retryable=False)
    except asyncio.CancelledError:
        # CancelledError is BaseException — NOT caught by `except Exception`
        # below — so without this neither confirm_step nor fail_step runs and
        # the claim is stranded in 'claimed'. Nothing recovers it: the reaper
        # refuses to reclaim a claim whose owner PROCESS is alive, and the owner
        # here is the server itself.
        #
        # This handler used to LOG and re-raise, by an explicit "observe, no fix
        # yet" decision while the cancellation trigger was still unknown — its
        # comment said so: "no behavior change: the orphan still happens". The
        # trigger is known now (a scheduler shutdown cancels every in-flight
        # tick at once — `_cancel_detached_ticks` for `poll_and_execute`'s
        # detached ticks, apscheduler's own job cancellation for the demo and
        # per-owner pollers — so ONE shutdown strands every in-flight claim
        # without this), so the claim goes back.
        from core.run_driver import release_claim_on_cancel
        release_claim_on_cancel(sf, claimed)
        raise
    except Exception as e:
        from core.llm_quota import is_quota_exhausted
        if is_quota_exhausted(e):
            # Park first, THEN release the claim. This still spends one retry —
            # the claim has to go back to 'pending' somehow and skillflow has no
            # unclaim — but exactly one, instead of max_retries in 15 minutes.
            _note_quota_exhausted(e)
            tick_log(project_id, "quota_exhausted", run=run_id[:8],
                     step=claimed.step_id,
                     hold=f"{_quota_hold_remaining():.0f}s")
        await asyncio.to_thread(
            sf.fail_step, claimed.token, str(e), retryable=True)

    # Sync project status to DB after each tick
    await _sync_status_off_the_loop(project_id)
    # A fenced tick already said `cancelled_mid_step`, with the reason. Adding
    # an `executed` line after it is not extra detail, it is a second line
    # contradicting the first.
    if not _fenced:
        tick_log(project_id, "executed", run=run_id[:8], step=claimed.step_id,
                 confirm_returned=_confirm_returned,
                 elapsed=f"{_time.time() - _t0:.1f}s")


def _emit_checkpoint_sse(project_id: str, run_id: str, step_id: str, label: str):
    """Push a checkpoint_reached SSE event to the global stream.

    Called from the status sync, which the tick runs on a worker thread
    (`_sync_status_off_the_loop`) so that sync can wait for `sf._lock` without
    stalling the loop. `api.sse_manager.push_global_event` is the SSE path's own
    thread-safe door — it holds the loop captured at startup — where asking
    THIS thread for "the event loop" (`asyncio.get_event_loop`) raised inside a
    worker and dropped every checkpoint event silently.
    """
    try:
        from api.sse_manager import push_global_event
        push_global_event({
            "type": "checkpoint_reached",
            "project_id": project_id,
            "run_id": run_id,
            "step_id": step_id,
            "label": label,
        })
    except Exception:
        pass  # Best-effort; checkpoint polling via GET still works


# A failed run's own error is often useless on its own: skillflow reports loop
# exhaustion as a bare "Cycle limit exceeded" and frequently leaves error_reason
# unset entirely. The text that actually tells you what to fix — which gate failed
# and why — was written to the trace by the failing tool. Recover it here so the
# dashboard shows the reason instead of a shrug.
_VAGUE_FAILURES = ("", "unknown", "cycle limit exceeded", "none",
                   "max total steps", "max_total_steps")


def _is_vague(base: str) -> bool:
    """Is this failure reason still a shrug once its framework detail is stripped?

    skillflow >=1.5.30 no longer computes-and-discards the reason on its own side:
    a run that dies on an exhausted `max_loop` re-reads the `from_file` targets of
    the edges it could not match and prepends the human-readable field, then names
    the edge —

        Cycle limit exceeded — continuity_report.json violations: 字数超限 …
                               (edges: All transitions from 'continuity_check' …)

    That is strictly more than we had, but it broke the check it fed: an EXACT
    match against the whole string stopped recognising "Cycle limit exceeded", so
    the tool feedback in the trace — often more specific than the routing file, and
    the only thing that speaks when the gate wrote no file at all — stopped being
    looked up. Match the HEAD of the reason instead, so both details survive and
    are concatenated. skillflow leaves the bare base byte-identical when it finds
    no reason (a flag-routed loop has no `from_file` edge to read), so the plain
    string must keep testing vague too.
    """
    head = base.lower().split(" — ")[0].split(" (edges:")[0].strip()
    return head in _VAGUE_FAILURES


def _already_said(base: str, detail: str) -> bool:
    """True when the trace detail is what skillflow already put in the base.

    Both sides can end up quoting the same routing file, and "X — Y — Y" reads
    like two failures. The detail is `"<step_id>: <message>"`; only the message is
    comparable, since the base never carries a step id.
    """
    message = detail.split(": ", 1)[1] if ": " in detail else detail
    return bool(message) and message in base


async def _advance_off_the_loop(sf, run_id: str, project_id: str = ""):
    """``advance_run`` in a worker thread, so a tool step cannot stop the server.

    advance_run executes inline TOOL steps itself, synchronously. Those are not
    all quick: the Godot gates POST to the builder sidecar with
    ``urllib.request.urlopen`` and wait — 5m41s for the play-test and 4m43s for
    the vision pass, measured 2026-08-23. Called straight from the tick, that
    ran on the event loop, so for those twelve minutes the process answered
    nothing: /health, the SSE stream and every API request returned code 000
    while `docker stats` showed the container at 102% CPU, cheerfully working.
    It came back only after a restart. Raising or lowering the gate timeouts is
    no answer — they were raised on purpose, because at 420 s the play-test gate
    timed out silently and recorded `gate_skipped: true` beside `passed: true`,
    which is a gate vanishing as a pass.

    Nothing about the tick needed to be ON the loop; it blocked there only
    because a tick that blocks is a tick that cannot be re-entered, and that
    accident was carrying the mutual exclusion. It no longer has to: the
    per-project lock is a threading.Lock that EVERY poller takes at dispatch
    (`poll_and_execute`, `poll_and_execute_demo`, `poll_and_execute_owner`, all
    through `_dispatch_detached_ticks`) and `_on_detached_tick_done` releases
    once the tick's task is done, so it is held across

    every await of the tick and a second tick for the same project fails its
    non-blocking acquire and logs `locked` — and a claim now names its
    owner, so nothing has to infer "still working" from "still blocked". Two
    concurrent `godot_compile` runs writing one $STEP_DIR is exactly what this
    ordering exists to prevent.

    skillflow's connection is opened with check_same_thread=False and its
    notifications bridge back to the loop with call_soon_threadsafe — agent
    steps have run in the executor pool all along, so this is the same
    boundary, not a new one.
    """
    return await asyncio.to_thread(
        _advance_recording_crashes, sf, run_id, project_id)


def _advance_recording_crashes(sf, run_id: str, project_id: str = ""):
    """``sf.advance_run`` — but a tool-step crash lands in the TRACE first.

    An inline tool step that raises produces a `tool_call` trace row and nothing
    else: no `tool_result`, no error. The exception unwinds through advance_run
    to APScheduler, which prints it to container stdout, and skillflow eventually
    fails the run with the generic "Tool step 'X' crashed 3 times — failing
    (likely a bug in the tool, not a transient error)". So the ONE fact that
    explains the failure exists only in a log nobody reads, while every surface
    that could show it — the trace viewer, `_failure_reason`, the dashboard — has
    nothing to work with.

    Observed on a live novel run whose three retries raised three DIFFERENT
    errors: an unregistered character, then a chapter-number mismatch caused by
    the first crash's partial write. The generic message hid both, and the
    second one is the interesting one — it says the tool is not atomic.

    Record, then re-raise: skillflow's crash counter and every retry semantic
    stay exactly as they were; only the silence is removed.
    """
    step_id, tool_name = _peek_inline_tool(sf, run_id)
    if tool_name:
        _push_phase_tick(project_id, run_id, step_id, "tool", tool_name)
    try:
        return sf.advance_run(run_id)
    except Exception as e:
        _record_tick_error(sf, run_id, project_id, e, "tool_step_crashed")
        raise
    finally:
        if tool_name:
            _push_phase_tick(project_id, run_id, step_id, "tool_done", tool_name)


def _peek_inline_tool(sf, run_id: str) -> tuple[str, str]:
    """(step_id, tool_name) IF the next advance_run will execute an inline tool.

    advance_run executes at most ONE inline tool step per call (the fast-path
    in skillflow core), so peeking current_node before the call attributes the
    coming execution exactly — this is what lets the liveness line say
    "工具执行中 · godot_playtest" through the minutes-long gate tools instead
    of going blank (agent-invoked tools are already ticked by the engine; tool
    NODES never reach the engine). Delegated native tools are excluded: the
    fast-path skips those, so a tick would wrap nothing.

    Best-effort by construction: any failure means "no tick", never a broken
    tick.
    """
    try:
        run = sf.get_run(run_id) or {}
        current = run.get("current_node")
        if run.get("status") != "running" or not current:
            return "", ""
        resolver = sf._get_resolver_for_run(run_id)
        if not resolver.is_tool(current):
            return "", ""
        node = resolver.get_node(current)
        raw_tool = getattr(node, "tool_name", "") or ""
        if sf._should_delegate_tool(raw_tool):
            return "", ""
        return current, (raw_tool or current)
    except Exception:
        return "", ""


def _push_phase_tick(project_id: str, run_id: str, step_id: str,
                     phase: str, tool_name: str) -> None:
    """Emit one liveness tick on the ephemeral SSE channel (never raises).

    Same event shape as the runner's llm_progress wrapper so the SPA handlers
    (Project.svelte / NodeTrace.svelte) need no second event type.
    """
    try:
        from api.sse_manager import push_global_event
        push_global_event({
            "type": "llm_progress",
            "project_id": project_id,
            "run_id": run_id,
            "step_id": step_id,
            "phase": phase,
            "tool": tool_name,
            "_ts": _time.time(),
        })
    except Exception:
        pass


# ── Tick log ────────────────────────────────────────────────────────
# The tick has nine ways to return and most of them were silent, so "the run is
# not moving" gave you nothing to look at: a stuck project looked exactly like an
# idle one. This is a rolling per-tick record of WHICH project was considered and
# WHAT the tick decided, on its own file so the 5-second cadence does not drown
# the container log.
#
# Idle ticks are coalesced to one heartbeat a minute. At 5s they are ~17k lines a
# day of "nothing to do", which would push the informative lines out of the
# rotation window — the opposite of the point. Every tick that picks a project is
# logged in full.
_TICK_LOG_MAX_BYTES = 5 * 1024 * 1024
_TICK_LOG_BACKUPS = 3
_TICK_IDLE_HEARTBEAT_S = 60
# A quota hold is the same shape of noise for the same reason: it repeats at tick
# cadence and says nothing new each time. A 5-hour window at 5s is ~3600 lines —
# enough on its own to evict the lines that explain what happened before it.
_TICK_HOLD_HEARTBEAT_S = 60
_tick_logger = None
_tick_last_idle = 0.0
_TICK_SKIP_HEARTBEAT_S = 60
_tick_last_skip = 0.0
# Keyed (outcome, project_id) — a dict, so it needs no `global` to mutate. Two
# projects can be stuck at once and each deserves its own heartbeat.
_TICK_STUCK_HEARTBEAT_S = 60
_tick_last_stuck: dict[tuple, float] = {}
_tick_last_hold = 0.0
# Waiting for input (`awaiting_brief`, `awaiting_seed`) and the `no_run` the
# ordinary tick logs right after them. Keyed (outcome, project_id) with a
# detail signature, so each project and each changed cause is visible at once
# and an unchanged repeat heartbeats on the existing 60s hold window.
_TICK_WAIT_OUTCOMES = ("awaiting_brief", "awaiting_seed", "no_run")
_tick_last_wait: dict[tuple, tuple[tuple, float]] = {}
# Paused terminal ticks are a per-project repeater too: an unchanged paused run
# is reported on every poll (20 identical lines in 95s observed live), and at
# 5s that is 17k lines a day for a project that is not going to move by itself.
# The signature keeps every real change — run, status, reason or detail —
# immediately visible, and any other outcome clears the entry so a pause that
# follows real progress is never hidden behind the old heartbeat window.
_TICK_PAUSED_HEARTBEAT_S = 60
_tick_last_paused: dict[str, tuple[tuple, float]] = {}
# The writer thread that owns the tick log's file object. Module level so the
# process can drain it at exit (`_drain_tick_log`) and so a test can see it.
_tick_listener = None


def _drain_tick_log() -> None:
    """Write out every queued tick-log record, then stop the writer thread.

    Registered with atexit, and the only honest answer to "what about the
    records still in the queue when the process ends": `QueueListener.stop()`
    puts its sentinel at the TAIL of the queue and then JOINS the writer, so
    every record enqueued before it is formatted into the file, in order,
    before this returns.

    Idempotent and never raises: an observability path must not be able to fail
    a shutdown.
    """
    global _tick_listener, _tick_logger
    listener, _tick_listener = _tick_listener, None
    lg, _tick_logger = _tick_logger, None
    if listener is not None:
        try:
            listener.stop()
        except Exception:
            pass
    # Detach the (now writer-less) queue handler so a later call rebuilds the
    # whole pipeline instead of enqueueing into a queue nobody reads.
    if lg is not None:
        for h in list(lg.handlers):
            try:
                lg.removeHandler(h)
                h.close()
            except Exception:
                pass


def _get_tick_logger():
    global _tick_logger, _tick_listener
    if _tick_logger is not None:
        return _tick_logger
    import queue
    from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
    lg = logging.getLogger("aitelier.scheduler.tick")
    lg.propagate = False          # its own file; not the container log
    lg.setLevel(logging.INFO)
    if not lg.handlers:
        try:
            from core.datadir import aitelier_home
            d = aitelier_home() / "logs"
            d.mkdir(parents=True, exist_ok=True)
            dest = RotatingFileHandler(d / "scheduler_ticks.log",
                                       maxBytes=_TICK_LOG_MAX_BYTES,
                                       backupCount=_TICK_LOG_BACKUPS,
                                       encoding="utf-8")
            # No formatter on the destination: the record handed to the writer
            # is already formatted (see the QueueHandler below), and formatting
            # it twice would duplicate the asctime.
            dest.setFormatter(logging.Formatter("%(message)s"))
        except Exception:
            lg.addHandler(logging.NullHandler())   # never break a tick over logging
            _tick_logger = lg
            return lg
        # `tick_log` is called from the event loop (the 5s apscheduler job and
        # every detached tick), so the write(2) must not happen there: the
        # 2026-12-03 watchdog dump captured a 26.181s stall whose watched-loop
        # leaf was this logger's own flush. Unbounded queue → the loop can only
        # ever enqueue; one writer thread → rotation still happens exactly
        # once, in order, against one file object.
        q: queue.Queue = queue.Queue(-1)
        qh = QueueHandler(q)
        qh.setFormatter(logging.Formatter(
            "%(asctime)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ"))
        listener = QueueListener(q, dest)
        # Start the writer BEFORE the logger can enqueue into the queue. The
        # obvious order (attach, then start) has a failure mode the inline
        # version this replaced never had: a thread that cannot start leaves a
        # QueueHandler on a logger whose queue nobody reads, i.e. every tick's
        # line silently dropped while `tick_log()` reports success — silence
        # dressed as logging. Instead, a writer that refuses to start leaves the
        # logger exactly as the old inline path's NullHandler fallback did
        # (records are dropped, no tick breaks) but UNCACHED, so the next tick
        # retries the wiring instead of pinning the loss for the process's life.
        try:
            listener.start()
        except Exception:
            try:
                dest.close()
            except Exception:
                pass
            return lg
        lg.addHandler(qh)
        atexit.register(_drain_tick_log)
        _tick_listener = listener
    _tick_logger = lg
    return lg


def tick_log(project_id: str, outcome: str, **detail) -> None:
    """One line per tick: which project, what the tick decided, why.

    `outcome` is a short stable token so the log greps cleanly — `idle`,
    `locked`, `advanced`, `claim_failed`, `no_claim`, `executed`, `terminal`,
    `quota_exhausted`, `quota_hold`, `awaiting_brief`.

    `idle`, `quota_hold` and `awaiting_brief` are coalesced to one heartbeat a
    minute: all repeat at tick cadence and carry no new information, and at 5s
    any one of them alone fills the rotation window with lines nobody needs.
    A `terminal` line for a `paused` run coalesces PER PROJECT the same way:
    unchanged pauses repeat the same run/status/detail on every poll, while any
    change in that signature emits at once. Any other outcome for the project
    clears the entry, so a pause after real progress is never hidden.

    `wedged` and `no_claim` coalesce too, but PER PROJECT. They repeat for the
    same reason and at the same cadence — a wedge that claiming cannot resolve
    emits both on every tick, ~34k lines a day, which is more than the flood
    this heartbeat exists to prevent. Per project rather than globally because,
    unlike `idle`, two projects can wedge at once and the operator needs to see
    which; and `no_claim` only became a tick-cadence repeater when the wedge
    branch below started falling through to Phase B instead of returning.
    `locked` and `at_capacity` coalesce per project for the same reason: the
    poller reports every in-flight or over-cap project on every poll.
    """
    global _tick_last_idle, _tick_last_hold, _tick_last_skip
    try:
        paused_key = project_id or "-"
        is_paused = outcome == "terminal" and detail.get("status") == "paused"
        if not is_paused:
            # Any other outcome is a transition away from paused. Forget the
            # old heartbeat so a later pause is emitted immediately instead of
            # waiting out a window that started before real progress.
            _tick_last_paused.pop(paused_key, None)
        if outcome not in _TICK_WAIT_OUTCOMES:
            # Same rule for waiting: real progress for this project clears its
            # waiting entries so a return to waiting is emitted immediately.
            for _w in _TICK_WAIT_OUTCOMES:
                _tick_last_wait.pop((_w, paused_key), None)
        if outcome == "idle":
            now = _time.time()
            if now - _tick_last_idle < _TICK_IDLE_HEARTBEAT_S:
                return
            _tick_last_idle = now
        elif outcome == "quota_hold":
            now = _time.time()
            if now - _tick_last_hold < _TICK_HOLD_HEARTBEAT_S:
                return
            _tick_last_hold = now
        elif outcome in _TICK_WAIT_OUTCOMES:
            # Normal waiting/no-run outcomes: coalesced per (outcome, project)
            # on the detail signature. One normal tick can emit
            # `awaiting_brief` and then `no_run` for the same project, so each
            # outcome keeps its own entry — a single per-project slot would be
            # overwritten by its sibling and never suppress anything.
            now = _time.time()
            wait_key = (outcome, paused_key)
            signature = tuple(sorted(
                (k, str(v)) for k, v in detail.items()
                if v not in (None, "")))
            previous = _tick_last_wait.get(wait_key)
            if (previous is not None and previous[0] == signature
                    and now - previous[1] < _TICK_HOLD_HEARTBEAT_S):
                return
            _tick_last_wait[wait_key] = (signature, now)
        elif is_paused:
            now = _time.time()
            signature = tuple(sorted(
                (k, str(v)) for k, v in detail.items()
                if v not in (None, "")))
            previous = _tick_last_paused.get(paused_key)
            if (previous is not None and previous[0] == signature
                    and now - previous[1] < _TICK_PAUSED_HEARTBEAT_S):
                return
            _tick_last_paused[paused_key] = (signature, now)
        elif outcome == "tick_skipped":
            # Same repeater shape as `idle`: a tool step that owns the interval
            # job for its whole duration (the 5_compile step declares 4800s) makes
            # APScheduler fire MAX_INSTANCES on EVERY tick until it returns —
            # measured 16,133 events in 5.2 days, which would become the log's
            # second-largest outcome and evict ~25% of the history it exists to
            # keep. One heartbeat a minute says the same thing.
            # evidence: evidence/playtest-budget-chain-20261108/report.json (receipt-8ebfdd95b6e746278e2ea2f9c5d9c16e)
            now = _time.time()
            if now - _tick_last_skip < _TICK_SKIP_HEARTBEAT_S:
                return
            _tick_last_skip = now
        elif outcome in ("wedged", "no_claim", "locked", "at_capacity"):
            # `locked` and `at_capacity` joined when ticks stopped holding the
            # job: every poll now sees an in-flight project and says so, where
            # before one long tick muted the poller entirely (`tick_skipped`).
            # A 26-minute gate would otherwise write ~300 identical lines.
            now = _time.time()
            key = (outcome, project_id or "-")
            if now - _tick_last_stuck.get(key, 0.0) < _TICK_STUCK_HEARTBEAT_S:
                return
            _tick_last_stuck[key] = now
        bits = " ".join(f"{k}={v}" for k, v in detail.items() if v not in (None, ""))
        _get_tick_logger().info(
            "project=%s outcome=%s%s", project_id or "-", outcome,
            (" " + bits) if bits else "")
    except Exception:
        pass          # observability must never be able to break the thing observed


def log_job_event(ev) -> None:
    """APScheduler anomaly → the tick log.

    Module level so the scheduler and its test run the same code: the first
    version of this lived inside the start function, and its test could only
    assert on this file's source text — which is why it could not see that the
    code read `scheduled_run_time` (singular, an EXECUTION-event field) off a
    SUBMISSION event that carries `scheduled_run_times`.

    A max-instances skip is the one outcome where the tick log's premise (one
    line per tick) fails silently: no project was picked, so there is no tick to
    write the line from.
    """
    from apscheduler.events import (
        EVENT_JOB_ERROR, EVENT_JOB_MISSED, EVENT_JOB_MAX_INSTANCES,
    )
    outcome = {EVENT_JOB_MAX_INSTANCES: "tick_skipped",
               EVENT_JOB_MISSED: "tick_missed",
               EVENT_JOB_ERROR: "tick_error"}.get(ev.code, "tick_event")
    when = (getattr(ev, "scheduled_run_times", None)
            or getattr(ev, "scheduled_run_time", None))
    if isinstance(when, (list, tuple)):
        when = when[0] if when else None
    exc = getattr(ev, "exception", None)
    tick_log("(scheduler)", outcome,
             job=getattr(ev, "job_id", "?"),
             scheduled=(when.isoformat() if hasattr(when, "isoformat")
                        else (str(when) if when else None)),
             # str + clip like every other error= call site: one line per tick is
             # this log's contract, and a pydantic ValidationError object turns
             # one call into eight physical lines.
             error=(str(exc)[:160].replace("\n", " ") if exc else None))


_TRANSIENT_CLAIM_MARKERS = (
    "database is locked",
    "database table is locked",
    "database is busy",
    "transaction is busy",
    "version conflict",
    "concurrent claim",
)


def _is_transient_claim_contention(exc: RuntimeError) -> bool:
    """Only known contention is allowed to retry without a durable bound."""
    message = " ".join(str(exc).lower().split())
    return any(marker in message for marker in _TRANSIENT_CLAIM_MARKERS)


def _record_and_settle_claim_precondition(sf, run_id: str, project_id: str,
                                          exc: RuntimeError) -> tuple[bool, int]:
    """Record one claim precondition and fail after an identical durable run.

    claim_next_step performs output-target preparation inside its transaction.
    When preparation raises, the step row returns to pending; there is therefore
    no claim token or executor failure to mark.  Trace is the durable host-owned
    ledger available on both sides of a process restart.
    """
    import hashlib
    message = " ".join(str(exc).split())
    try:
        run = sf.get_run(run_id) or {}
    except Exception:
        run = {}
    step_id = run.get("current_node") or "unknown"
    step_instance_id = 0
    try:
        pending = [row for row in sf.get_steps(run_id)
                   if row.get("step_id") == step_id
                   and row.get("status") == "pending"]
        if pending:
            step_instance_id = max(int(row.get("id") or 0) for row in pending)
    except Exception:
        pass
    fingerprint = hashlib.sha256(
        f"{type(exc).__name__}\0{step_id}\0{step_instance_id}\0{message}".encode("utf-8")
    ).hexdigest()
    payload = {
        "error": f"{type(exc).__name__}: {message}",
        "failure_fingerprint": fingerprint,
        "project_id": project_id or run.get("project_id") or "",
        "run_id": run_id,
        "owning_step": step_id,
        "step_instance_id": step_instance_id,
        "recovery": ("Resume/recover that owning step after reconciling its retained "
                     "worktree; never clean, commit, or discard unknown dirty files."),
    }
    try:
        sf.trace(run_id, "scheduler", "claim_precondition_failed", payload,
                 step_id=step_id, step_instance_id=step_instance_id or None,
                 project_id=project_id or run.get("project_id") or "")
    except Exception:
        pass

    count = 0
    try:
        rows = sf.trace_query(
            run_id,
            "SELECT payload_json FROM skillflow_trace "
            "WHERE run_id = ? AND event = ? "
            "AND step_id = ? AND step_instance_id IS ? ORDER BY seq DESC LIMIT ?",
            (run_id, "claim_precondition_failed", step_id,
             step_instance_id or None, _MAX_IDENTICAL_CLAIM_PRECONDITIONS),
        )
        for row in rows:
            raw = row["payload_json"] if hasattr(row, "keys") else row[0]
            item = json.loads(raw)
            if item.get("failure_fingerprint") != fingerprint:
                break
            count += 1
    except Exception:
        # Without the durable ledger, do not guess that the threshold was met.
        # The event/error log still exposes the condition for an operator.
        count = 0

    settled = count >= _MAX_IDENTICAL_CLAIM_PRECONDITIONS
    if settled:
        reason = (
            f"Claim precondition for owning step {step_id} repeated {count} "
            f"times (run_id={run_id}, project_id={project_id}, "
            f"step_instance_id={step_instance_id or 'unknown'}). {message} "
            "Resume/recover that owning step after reconciling its retained "
            "worktree; do not clean, commit, or discard unknown dirty files."
        )
        try:
            sf.fail_run(run_id, reason)
        except Exception:
            settled = False
    logging.getLogger("aitelier.scheduler").warning(
        "claim precondition on run %s project=%s step=%s count=%d/%d: %s",
        run_id, project_id, step_id, count,
        _MAX_IDENTICAL_CLAIM_PRECONDITIONS, message)
    return settled, count


def _record_unclaimable_successor(sf, run_id: str,
                                  project_id: str) -> dict | None:
    """Make an unexplained agent-successor ``None`` durable and bounded.

    SkillFlow owns transition resolution and claim CAS.  AItelier owns the
    scheduler loop: once ``claim_next_step`` has returned ``None``, repeating
    ``wedged``/``no_claim`` forever is a host liveness failure.  Inline tools,
    gates and loops legitimately are not agent-claimable, and an existing
    claim or admitted operation has a real owner, so none of those enter this
    recovery path.

    The first identical observation records ``recovery_required``.  A second
    observation fails the run with the exact predecessor, successor and row
    state.  No implementation step is re-opened while these observations are
    made: ``current_node`` remains the unavailable successor throughout.
    """
    import hashlib

    try:
        run = sf.get_run(run_id) or {}
        successor = run.get("current_node") or ""
        if run.get("status") != "running" or not successor:
            return None
        resolver = sf._get_resolver_for_run(run_id)
        node = resolver.get_node(successor)
        if resolver.is_gate(successor) or resolver.is_loop(successor):
            return None
        if (node is not None and resolver.is_tool(successor)
                and not sf._should_delegate_tool(node.tool_name)):
            return None
        if _has_active_claim(sf, run_id):
            return None

        with sf._ro() as conn:
            latest = conn.execute(
                "SELECT id, status FROM skillflow_steps "
                "WHERE run_id = ? AND step_id = ? ORDER BY id DESC LIMIT 1",
                (run_id, successor),
            ).fetchone()
            predecessor = conn.execute(
                "SELECT step_id, id FROM skillflow_steps "
                "WHERE run_id = ? AND status = 'completed' "
                "ORDER BY completion_seq DESC, id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        predecessor_id = predecessor["step_id"] if predecessor else "<begin>"
        predecessor_instance = int(predecessor["id"]) if predecessor else 0
        successor_instance = int(latest["id"]) if latest else 0
        successor_state = latest["status"] if latest else "missing"
        fingerprint = hashlib.sha256(
            (f"{predecessor_id}\0{predecessor_instance}\0{successor}\0"
             f"{successor_instance}\0{successor_state}").encode("utf-8")
        ).hexdigest()
        payload = {
            "project_id": project_id or run.get("project_id") or "",
            "run_id": run_id,
            "predecessor": predecessor_id,
            "predecessor_instance_id": predecessor_instance,
            "successor": successor,
            "successor_instance_id": successor_instance,
            "successor_state": successor_state,
            "successor_type": "missing" if node is None else node.step_type,
            "failure_fingerprint": fingerprint,
            "recovery_required": True,
            "reason": (
                f"confirmed predecessor '{predecessor_id}' (instance "
                f"{predecessor_instance}) points to agent successor "
                f"'{successor}' (instance {successor_instance or 'missing'}, "
                f"state {successor_state}), but claim_next_step returned None "
                "with no claimed step or admitted operation"
            ),
        }
        sf.trace(run_id, "scheduler", "successor_claim_blocked", payload,
                 step_id=successor,
                 step_instance_id=successor_instance or None,
                 project_id=payload["project_id"])
        rows = sf.trace_query(
            run_id,
            "SELECT payload_json FROM skillflow_trace WHERE run_id = ? "
            "AND event = 'successor_claim_blocked' ORDER BY seq DESC LIMIT 2",
            (run_id,),
        )
        count = 0
        for row in rows:
            raw = row["payload_json"] if hasattr(row, "keys") else row[0]
            if json.loads(raw).get("failure_fingerprint") == fingerprint:
                count += 1
        failed = count >= 2
        if failed:
            sf.fail_run(run_id, "Successor claim recovery failed: " + payload["reason"])
        return {**payload, "failed": failed, "observations": count}
    except Exception as exc:
        logging.getLogger("aitelier.scheduler").warning(
            "successor claim recovery inspection failed", exc_info=True)
        reason = (
            "Successor claim recovery inspection failed for run "
            f"'{run_id}': {type(exc).__name__}: {exc}"
        )
        try:
            sf.fail_run(run_id, reason)
        except Exception:
            logging.getLogger("aitelier.scheduler").warning(
                "could not fail run after successor recovery inspection error",
                exc_info=True)
        return {
            "failed": True,
            "successor": "unknown",
            "predecessor": "unknown",
            "reason": reason,
        }


def _record_tick_error(sf, run_id: str, project_id: str, exc: BaseException,
                       event: str) -> None:
    """Put a tick-path exception where someone can read it.

    Shared by the two phases that can blow up with the answer in hand and no
    surface to put it on. Best-effort: it runs while something is already going
    wrong and must never replace the original error with its own.
    """
    try:
        run = sf.get_run(run_id) or {}
        node = run.get("current_node") or ""
        sf.trace(run_id, "tool_result", event,
                 {"error": f"{type(exc).__name__}: {exc}", "step_id": node},
                 step_id=node,
                 project_id=project_id or run.get("project_id") or "")
    except Exception:
        pass          # the logging below is the fallback surface
    import logging as _lg
    _lg.getLogger("aitelier.scheduler").warning(
        "%s on run %s (%s): %s", event, run_id, project_id, exc)


def _test_gate_attribution(run_id: str) -> str:
    """Why an implement<->test loop kept going round, for the terminal reason.

    Run 024cfec6 died with a bare `Cycle limit exceeded` after four implement
    laps. The answer was in `coding_impl/test/test_report.json` the whole time —
    three failures, none of them the round's, over a baseline that was never
    taken — and the only way to it was opening the workspace by hand.

    It is not in the trace: skillflow records a tool step's result as
    `{"source": "tool_step", "written": ..., "passed": false}` and drops the
    rest of the tool's return dict, so `_last_trace_error` can only say
    "check failed". What the trace DOES keep is the params of the call,
    including the `out_dir` the gate wrote to — so the report is reachable by a
    path the run itself recorded, not one reconstructed here.
    """
    from pathlib import Path
    from api.dependencies import get_skillflow
    try:
        rows = get_skillflow().trace_query(
            run_id,
            "SELECT step_id, payload_json FROM skillflow_trace "
            "WHERE run_id = ? AND payload_json LIKE '%run_tests%' "
            "ORDER BY seq DESC LIMIT 25",
            (run_id,))
    except Exception:
        return ""
    for row in rows:
        try:
            params = (json.loads(row["payload_json"]) or {}).get("params") or {}
        except (ValueError, TypeError):
            continue
        if params.get("step_name") != "run_tests":
            continue
        out_dir = params.get("out_dir")
        if not out_dir:
            continue
        try:
            report = json.loads(
                (Path(out_dir) / "test_report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        line = _attribution_line(report)
        if line:
            return f"{row['step_id']}: {line}"
    return ""


def _attribution_line(report: dict) -> str:
    """One short line: the red test, the baseline state, what that can claim.

    Front-loaded because the caller's caller keeps only the first 160
    characters of the whole reason for the DB status column (after a
    `failed:` prefix and the run's own error text). The first failing test key
    therefore comes FIRST, then the state and `attribution UNKNOWN` where it
    applies; a long wording ahead of the test name would push the one thing a
    reader can act on out of the column.

    What each `baseline_state` may honestly say (see `_apply_baseline`):

      * `compared` — a baseline file already existed and this run diffed
        against it: "N of M failures NEW since the observed baseline". That is
        a change since the snapshot that was observed, NOT a statement about
        the whole round: the snapshot is per worktree and was first observed
        at some earlier run.
      * `seeded` — this run TOOK the snapshot from its own failures: the first
        observation. The report carries no timestamp or ordering relative to
        the round's edits, so it proves neither "before" nor "after";
        `new_failures` is empty by construction. Attribution UNKNOWN. (In
        `configs/coding_impl.yaml` the `baseline` step, with
        `prechange_capture`, runs before `implement` and the `test` step reads
        it through `prechange_from` — that is a separate machine protocol; this
        generic state alone does not say which run took the snapshot.)
      * `unavailable` — no `state_dir` (step lacks `capability: stateful`).
      * `unreadable` — corrupt baseline file or unkeyable failure identities.
      * `unmeasured` — no trustworthy verdict (storage refusal, declared
        absence, non-zero exit with no failure identities).
      * anything else / missing — the report carries no usable state.

    Each says its own cause; none is folded into another's wording.
    """
    if not isinstance(report, dict) or report.get("passed") is not False:
        return ""
    failures = [str(f) for f in (report.get("failures") or [])]
    new = [str(f) for f in (report.get("new_failures") or [])]
    raw_state = report.get("baseline_state")
    state = str(raw_state) if raw_state else "absent"
    known = len(report.get("baseline_failures") or [])
    err = " ".join(str(report.get("baseline_error") or "").split())[:60]
    n = len(failures)
    named = failures
    if state == "compared":
        body = (f"{len(new)} of {n} failures NEW since the observed baseline "
                f"(compared, {known} known-red)")
        named = new or failures
    elif state == "seeded":
        body = f"seeded: attribution UNKNOWN (first observed; {n} failed)"
    elif state == "unavailable":
        body = (f"unavailable: attribution UNKNOWN "
                f"({n} failed; no state_dir)")
    elif state == "unreadable":
        body = (f"unreadable: attribution UNKNOWN ({n} failed"
                + (f"; {err}" if err else "") + ")")
    elif state == "unmeasured":
        body = (f"unmeasured: attribution UNKNOWN ({n} failed"
                + (f"; {err}" if err else "") + ")")
    elif state == "absent":
        body = f"attribution UNKNOWN ({n} failed; no baseline_state)"
    else:
        body = (f"attribution UNKNOWN ({n} failed; "
                f"baseline_state {state[:20]!r})")
    if not named:
        return body
    # The key goes first and is bounded so that, behind the caller's own
    # `failed:<error> — <step>: ` prefix, the state still lands in 160 chars.
    return f"{_display_key(_failure_key_of(named[0]))} — {body}"


def _display_key(key: str, cap: int = 60) -> str:
    """A failure key short enough for the status column, test name intact.

    Redundant path context goes first: the directories, then the file name.
    The test identity after the first `::` is only cut when it alone exceeds
    the cap — a long directory prefix never costs the function name.
    """
    if len(key) <= cap:
        return key
    path, sep, test = key.partition("::")
    if not sep:
        return key[:cap]
    in_file = f"{path.rsplit('/', 1)[-1]}::{test}"
    if len(in_file) <= cap:
        return in_file
    return test[:cap]


def _failure_key_of(failure: str) -> str:
    """The run-to-run-stable identity of a failure line, UNBOUNDED.

    No cap here: a deep pytest path can exceed any fixed prefix length, and
    cutting before `_display_key` sees the key would erase the test name it
    exists to keep. The only bound is the one `_display_key` applies to the
    final displayed text.
    """
    try:
        from aitelier.tools.run_tests.impl import _failure_key
        return _failure_key(failure)
    except Exception:
        return " ".join(str(failure).split())


def _last_trace_error(run_id: str) -> str:
    """Newest trace payload for this run that records an error or a failed check."""
    from api.dependencies import get_skillflow
    try:
        rows = get_skillflow().trace_query(
            run_id,
            "SELECT step_id, payload_json FROM skillflow_trace "
            "WHERE run_id = ? AND (payload_json LIKE '%error%' OR payload_json LIKE '%false%') "
            "ORDER BY seq DESC LIMIT 25",
            (run_id,))
    except Exception:
        return ""
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            continue
        err = payload.get("error")
        if isinstance(err, str) and err.strip():
            return f"{row['step_id']}: {' '.join(err.split())}"
        if payload.get("passed") is False:
            fb = payload.get("feedback")
            detail = " ".join(fb.split()) if isinstance(fb, str) and fb.strip() else "check failed"
            return f"{row['step_id']}: {detail}"
    return ""


# A failed run is terminal: its reason cannot change, but the status sync runs on
# EVERY poll tick for such a project (_get_or_create_skillflow_run returns None for
# a failed run, so the tick falls through to _sync_project_status_to_db). Without a
# cache that is an unindexed LIKE scan of the whole trace table, forever.
_failure_reason_cache: dict[str, str] = {}
_FAILURE_CACHE_MAX = 256


def _failure_reason(run: dict) -> str:
    """The most actionable description of why a run failed (computed once per run)."""
    base = (run.get("error_reason") or run.get("error") or "").strip()
    if base and not _is_vague(base):
        return base
    run_id = run.get("id") or ""
    if run_id in _failure_reason_cache:
        return _failure_reason_cache[run_id]
    # The test gate first: `_last_trace_error` can only report "check failed"
    # for it (skillflow keeps three keys of a tool result), and a loop that
    # exhausted itself on the test gate is exactly the run whose reason is
    # otherwise a shrug.
    detail = _test_gate_attribution(run_id) or _last_trace_error(run_id)
    if detail and _already_said(base, detail):
        detail = ""
    reason = (f"{base} — {detail}" if base else detail) if detail else (base or "unknown")
    if run_id:
        if len(_failure_reason_cache) >= _FAILURE_CACHE_MAX:
            _failure_reason_cache.clear()      # bounded; recompute is cheap and rare
        _failure_reason_cache[run_id] = reason
    return reason


async def _sync_status_off_the_loop(project_id: str) -> None:
    """`_sync_project_status_to_db` on a worker thread.

    The tick's status sync is DB work top to bottom: the aitelier.db writes, the
    manifest re-read, `sf.get_steps`, and — through `_sync_task_statuses` — a
    read of the run's loop state on the SHARED SkillFlow connection. That read
    is issued under `sf._lock` like every other host statement on that
    connection (one connection, one lock: `_sf_statement_lock`), and a lock the
    EVENT LOOP can block on is exactly the stall that moved this tick's prologue
    onto threads in the first place (`_get_or_create_skillflow_run`'s call site:
    4 of the 20 loop-stack dumps of 2026-11-17 name this same run of reads,
    `_sync_project_status_to_db` → `sf.get_steps`). So the sync runs where it
    can wait for the lock: on the executor. Nothing in it needs the loop —
    `_emit_checkpoint_sse` hands its event to the SSE manager's own thread-safe
    door instead of asking this thread for "the" loop.
    """
    await asyncio.to_thread(_sync_project_status_to_db, project_id)


def _sync_project_status_to_db(project_id: str):
    """Write skillflow run status back to AItelier DB so the UI is not stale.

    A5 fix: also push current_project_step and completed_project_steps
    on every tick, not just on terminal states. Coarse-maps fine-grained
    skillflow node IDs (t_plan, t_impl, t_verify, ...) into the coarse
    DPE step IDs ("1", "2", "3", "5") the schema was designed for.
    """
    try:
        sf = get_skillflow()
        # get_run_by_project excludes completed runs, so the completing tick would
        # return early here and the project row would keep its last "running:N"
        # status forever. Fall back to the most recent run of any status.
        run = sf.get_run_by_project(project_id)
        if not run:
            all_runs = sf.list_runs(project_id)  # newest first
            if all_runs:
                # Prefer the run whose graph_name matches the project's
                # original config_name, so later runs (e.g. coding_task
                # after DPE) don't shadow the primary run's terminal status.
                proj = db.get_project(project_id)
                proj_config = proj.get("config_name", "") if proj else ""
                run = all_runs[0]  # default: newest
                if proj_config:
                    for r in all_runs:
                        if r.get("graph_name") == proj_config:
                            run = r
                            break
            else:
                run = None
        if not run:
            return
        from core.state_changes import reconcile_workflow_project
        reconcile_workflow_project(db, ws, sf, project_id)
        # Is this a DPE-style config (task loop, coarse step mapping)?
        has_task_loop = False
        manifest = None
        try:
            from api.dependencies import get_config_registry
            manifest = get_config_registry().get(run["graph_name"])
            has_task_loop = bool(manifest and manifest.has_task_loop)
        except Exception:
            has_task_loop = run["graph_name"] == "dpe_default_v2"

        # (see _failure_reason below for why a failed run's status is enriched)

        # Scheduler-owned generator (e.g. pipeline_forge): on completion, persist +
        # live-register the pipeline it produced so it's runnable as gen_<slug>.
        # Butler-driven generators register in _run_pipeline_until_checkpoint; a
        # scheduler-driven one has no such hook, so do it here (fire-once per run).
        if (run["status"] == "completed" and manifest
                and manifest.registers_generated_pipeline
                and run["id"] not in _registered_gen_runs):
            _registered_gen_runs.add(run["id"])
            try:
                from api.dependencies import register_pipeline_from_run
                proj = db.get_project(project_id) or {}
                pname = proj.get("name") or project_id
                reg = register_pipeline_from_run(run["id"], pname)
                _glog = logging.getLogger("aitelier.scheduler")
                if reg.get("error"):
                    _glog.warning("gen-pipeline registration failed for %s: %s",
                                  run["id"], reg["error"])
                else:
                    _glog.info("registered generated pipeline %s (%s)",
                               reg.get("config_name"), reg.get("action"))
            except Exception:
                logging.getLogger("aitelier.scheduler").warning(
                    "gen-pipeline registration errored for %s", run["id"],
                    exc_info=True)

        steps = sf.get_steps(run["id"])
        completed = [s["step_id"] for s in steps if s["status"] == "completed"]
        current_step = run.get("current_node", "")

        # Derive a human-readable status label
        status = run["status"]
        if status == "paused" and current_step:
            resolver = sf._get_resolver_for_run(run["id"])
            # current_node is the step AFTER the checkpoint (e.g. the review step).
            # Find the actual checkpoint step among completed steps to get its label.
            label = current_step
            checkpoint_step_id = ""
            if resolver:
                for s in reversed(steps):
                    if s["status"] == "completed":
                        node = resolver.get_node(s["step_id"])
                        if node and node.checkpoint:
                            label = node.checkpoint_label or s["step_id"]
                            checkpoint_step_id = s["step_id"]
                            break
            status = f"checkpoint:{label}"

            # Emit checkpoint_reached SSE (once per pause; cleared on resume)
            key = (run["id"], checkpoint_step_id or label)
            if checkpoint_step_id and key not in _checkpoint_emitted:
                _checkpoint_emitted.add(key)
                _emit_checkpoint_sse(project_id, run["id"], checkpoint_step_id, label)
        elif status == "running" and current_step:
            # AT-15: use fine-grained step_id so the dashboard shows
            # "▶ Implementer" instead of "▶ PM" for all task-loop steps.
            status = f"running:{current_step}"
        elif status == "failed":
            status = f"failed:{_failure_reason(run)[:160]}"

        # Clear checkpoint emission keys when run leaves paused — enables
        # re-emission on the NEXT pause (e.g. rejection loop-back, task loop).
        if run["status"] != "paused":
            to_drop = [k for k in _checkpoint_emitted if k[0] == run["id"]]
            for k in to_drop:
                _checkpoint_emitted.discard(k)

        # Push step + status into aitelier.db so the UI sees live progress.
        # AT-15: use fine-grained step_id (e.g. "t_impl") not coarse ("3").
        if has_task_loop:
            completed_coarse = sorted({COARSE_MAP.get(s, s) for s in completed})
            db.update_project(
                project_id,
                status=status,
                current_project_step=current_step,
                completed_project_steps=json.dumps(completed_coarse),
            )
        else:
            # Generic config: no coarse DPE-step mapping, no task loop.
            db.update_project(
                project_id,
                status=status,
                current_project_step=current_step,
            )
        db.set_project_meta_state(project_id, run["status"])

        if has_task_loop:
            # Re-read the PM's manifest on EVERY tick, not only when the task
            # table is empty. Step 3 is not written once: a goal loop, a review
            # reject or a retry promotes a NEW tasks/ set over the old one. The
            # only other resync hook lives inside the tick's try-block *after*
            # sf.confirm_step, so a re-plan whose confirm raised never reaches
            # it (live: jinyong-cultivate 2026-08-23 — step 3 re-ran into 8
            # `fix_*` tasks, confirm died on "version mismatch" after a reclaim,
            # and the rows stayed frozen on the superseded 14-task manifest:
            # the API read 0/14 while the loop was at 6/8). Cheap to call:
            # _sync_task_manifest_to_db is content-addressed via the
            # .tasks_synced_hash digest and no-ops when nothing changed.
            _sync_task_manifest_to_db(project_id)
            # Derive per-task status from the skillflow task-loop progress so the
            # dashboard task badge isn't stuck at "pending" after tasks finish.
            _sync_task_statuses(project_id, run, sf)
    except Exception as e:
        import logging
        logging.getLogger("aitelier.scheduler").error(
            f"_sync_project_status_to_db failed for {project_id}: {e}",
            exc_info=True,
        )


def _sync_task_statuses(project_id: str, run: dict, sf):
    """Update aitelier.db `tasks` rows from the skillflow task-loop index.

    The DPE task loop iterates over manifest items; nothing was advancing the
    `tasks` table, so rows stayed 'pending' even after the project completed.
    We map loop progress -> task rows by order (rows are created in manifest
    order; the loop iterates that same order):
      - run completed                -> all tasks completed
      - index i: tasks[<i] completed, tasks[i] running, tasks[>i] pending
    """
    try:
        from models.schemas import TaskStatus
    except Exception:
        return
    tasks = db.list_tasks_by_project(project_id)
    if not tasks:
        return
    tasks = sorted(tasks, key=lambda t: t["id"])  # manifest insertion order

    if run["status"] == "completed":
        for t in tasks:
            # Don't resurrect SUPERSEDED audit rows into completed.
            if t["status"] not in (TaskStatus.COMPLETED.value,
                                   TaskStatus.SUPERSEDED.value):
                db.complete_task(t["id"])
        return
    if run["status"] == "failed":
        # AT-16: mark any running tasks as failed so the dashboard
        # doesn't show them as "running" forever after a run failure.
        for t in tasks:
            if t["status"] == TaskStatus.RUNNING.value:
                db.update_task_status(t["id"], TaskStatus.FAILED.value)
        return
    if run["status"] == "paused":
        return  # leave task states as-is (no task-loop progress to sync)

    # Active run: read the task-loop state.
    # Use completed_items (v2 set-based tracking) to compute the index.
    # current_index is deprecated and may be stale/absent.
    try:
        # Statement only, under the engine's connection lock: the tick path
        # reaches this from `_sync_status_off_the_loop`, i.e. on a worker
        # thread, and every project ticks this same text
        # (`_sf_statement_lock`). Not held across the aitelier.db writes above
        # or the task updates below.
        with _sf_statement_lock(sf):
            row = sf._conn.execute(
                "SELECT current_index, completed_items, items_json FROM skillflow_loop_state "
                "WHERE run_id = ?", (run["id"],),
            ).fetchone()
    except Exception:
        row = None
    if not row:
        return
    # Prefer completed_items (set of done task keys) over current_index.
    import json as _json
    try:
        completed = _json.loads(row[1]) if row[1] else []
    except Exception:
        completed = []
    completed_keys = set(completed)
    idx = len(completed)
    try:
        items = _json.loads(row[2]) if row[2] else []
    except Exception:
        items = []
    active_keys = set(items)              # keys in the current loop plan
    current_key = items[idx] if 0 <= idx < len(items) else None

    # Terminal states are immutable audit history — never downgrade them.
    # (This is the goal-loop data-loss fix: previously a positional sync
    # downgraded a COMPLETED task to PENDING when the loop reset
    # completed_items, after which the manifest resync deleted it.)
    TERMINAL = {TaskStatus.COMPLETED.value, TaskStatus.SUPERSEDED.value,
                TaskStatus.FAILED.value}

    # Supersede-and-clone: a COMPLETED task whose key is still planned (in the
    # loop's item list) but has dropped out of completed_items is being RE-RUN
    # by a goal-loop. Archive the prior attempt as SUPERSEDED and clone a fresh
    # PENDING re-run row, so the completed history is preserved (auditable
    # generations) instead of being overwritten. The clone owns row creation, so
    # this is correct regardless of when the manifest resync runs.
    keyed = all(t.get("manifest_key") for t in tasks)
    if keyed and active_keys:
        nonterminal_keys = {t["manifest_key"] for t in tasks
                            if t["status"] in (TaskStatus.PENDING.value,
                                               TaskStatus.RUNNING.value)}
        for t in tasks:
            key = t["manifest_key"]
            if (t["status"] == TaskStatus.COMPLETED.value
                    and key in active_keys and key not in completed_keys
                    and key not in nonterminal_keys):  # idempotent: no live re-run row yet
                db.supersede_task(t["id"])

    for i, t in enumerate(tasks):
        if t["status"] in TERMINAL:
            continue  # immutable — never downgrade
        if keyed:
            key = t["manifest_key"]
            if key in completed_keys:
                want = TaskStatus.COMPLETED.value
            elif key == current_key:
                want = TaskStatus.RUNNING.value
            else:
                want = TaskStatus.PENDING.value
        else:  # legacy rows without manifest_key: positional fallback
            want = (TaskStatus.COMPLETED.value if i < idx
                    else TaskStatus.RUNNING.value if i == idx
                    else TaskStatus.PENDING.value)
        if t["status"] != want:
            if want == TaskStatus.COMPLETED.value:
                db.complete_task(t["id"])
            else:
                db.update_task_status(t["id"], want)



# ── Polling ──────────────────────────────────────────────────────────

# How many DIFFERENT projects may have a tick in flight at once, across every
# poll — not per poll: ticks outlive the poll that started them (see
# `poll_and_execute`). Same project stays strictly serial — that is the
# per-project lock's job. The bound exists because each slot can hold an LLM
# call: unbounded fan-out would turn a queue of projects into a burst of
# concurrent model requests.
MAX_CONCURRENT_PROJECTS = int(_os.getenv("AITELIER_MAX_CONCURRENT_PROJECTS", "4"))

# The ticks `poll_and_execute` started that have not finished, by project. It is
# what the cap counts and what a scheduler shutdown cancels. Touched only on the
# event loop (dispatch and the done callback), so no lock of its own.
_detached_ticks: dict[str, asyncio.Task] = {}

# Which scheduler owns each of those ticks: the owner_email for a per-owner
# poller, None for the main/demo pollers. Stopping ONE owner's scheduler
# (`stop_scheduler(owner_email)`) must cancel only that owner's in-flight
# ticks — another live owner's ticks, claims and retry budget stay untouched.
# A main/backend shutdown passes no owner and still cancels everything.
_detached_tick_owners: dict[str, "str | None"] = {}

# How often the poller re-asks whether a held checkout lease can be released.
# A lease is released on the tick where its run goes terminal — but a run that
# ends while DRAINING is still holding admitted operations then, so the answer
# that tick is "retain", and `get_active_projects` never selects that project
# again (it builds its candidate set from running/paused runs only). Without a
# retry the checkout stays leased until the process restarts, which is the
# blocking case the independent review found.
#
# It runs on EVERY entry, not on the idle path: a busy queue is never idle, and
# the lease would then wait for a restart precisely on the hosts that have the
# most runs. Bounded by an interval so it is not per-tick work: the query is two
# small selects per held lease, and there are normally zero.
_LEASE_SWEEP_INTERVAL_S = float(_os.getenv("AITELIER_LEASE_SWEEP_SECONDS", "60"))
_last_lease_sweep = 0.0
_lease_sweep_reported: dict = {}
_worktree_sweep_reported: dict = {}
_index_sweep_reported: dict = {}



_IDLE_RETENTION_REASON_RE = None


def _worktree_retention_cause_key(reason: str):
    """Stable identity of a retained-worktree cause for log coalescing.

    Only the exact `idle <N>s; minimum <M>s` reason emitted by
    `run_resources.idle_eligible` drops its elapsed seconds (the configured
    minimum stays part of the key). Every other reason keeps its full text.
    """
    global _IDLE_RETENTION_REASON_RE
    if _IDLE_RETENTION_REASON_RE is None:
        import re as _re
        _IDLE_RETENTION_REASON_RE = _re.compile(
            r"idle (?:0|[1-9][0-9]*)s; minimum ([0-9]+)s", _re.ASCII)
    m = _IDLE_RETENTION_REASON_RE.fullmatch(reason)
    if m:
        return ("idle", m.group(1))
    return ("reason", reason)


def _sweep_ended_leases() -> None:
    """Ask every held lease whether its run is over and quiet. Retain on doubt.

    Deliberately NOT a new worker, timer or automation: it is one maintenance
    call on a path the scheduler already runs. It cannot release anything the
    reconciler would not — terminal AND drained, verified against the engine —
    so the failure mode of calling it too often is wasted queries, and the
    failure mode of a bug in it is a retained lease.
    """
    global _last_lease_sweep
    import time as _time
    now = _time.monotonic()
    if (now - _last_lease_sweep) < _LEASE_SWEEP_INTERVAL_S:
        return
    _last_lease_sweep = now
    try:
        from api.dependencies import get_skillflow
        sf = get_skillflow()
        report = run_isolation.reconcile_all_leases(db, sf)
        # Lease reconciliation already publishes index demand before the
        # worktree reaper runs. Reuse that report rather than scan every
        # retained root a second time in this same maintenance pass.
        resource_report = report["index_resources"]
    except Exception:
        import logging
        logging.getLogger("aitelier.scheduler").warning(
            "lease sweep failed", exc_info=True)
        return
    for rid in report.get("released", []):
        _lease_sweep_reported.pop(rid, None)
        tick_log("", "lease_released", run=rid[:8], reason="sweep")
    # Coalesced: a retained lease repeats its reason every sweep and would fill
    # the rotation window with a line nobody needs. Logged when it CHANGES.
    for r in report.get("retained", []):
        rid, reason = r["run_id"], (r["reason"] or "")[:200]
        if _lease_sweep_reported.get(rid) != reason:
            _lease_sweep_reported[rid] = reason
            tick_log("", "lease_retained", run=rid[:8], reason=reason)
    # Index retention is keyed by the FULL run id and the FULL reason text (no
    # digit stripping): an unchanged repeat is quiet, a first/changed cause is
    # logged. The cache is replaced by the set observed in this successful
    # report, so it is bounded by it and absent IDs retire (and re-log on
    # reappearance). A failed reconcile returned above, leaving it untouched.
    index_observed = {}
    for item in resource_report.get("retained", []):
        index_observed[item["run_id"]] = item.get("reason") or ""
    for rid in report.get("released", []):
        _index_sweep_reported.pop(rid, None)
    for rid, reason in index_observed.items():
        if _index_sweep_reported.get(rid) != reason:
            tick_log("", "index_retained", run=rid,
                     reason=reason[:200].replace("\n", " ").replace("\r", " "))
    _index_sweep_reported.clear()
    _index_sweep_reported.update(index_observed)


    # Lease release only says the run is terminal + quiet. Reaping is a second,
    # stricter decision: clean tree + locally provable integration (or explicit
    # discard). Merely pushed/open-PR work remains on disk until it has been
    # idle AITELIER_UNMERGED_REAP_AFTER_SECONDS; then only the directory goes,
    # after its HEAD is held by a verified ref.
    try:
        reap = run_isolation.reap_released_worktrees(db, sf)
    except Exception:
        import logging
        logging.getLogger("aitelier.scheduler").warning(
            "worktree reap sweep failed", exc_info=True)
        return
    # Report only new/changed causes from this same reaper observation. The
    # cache stores a cause key, not the raw text: the exact idle-retention
    # shape produced by run_resources.idle_eligible advances its elapsed
    # seconds every sweep, which is not a change of cause. Anything else —
    # including other text containing numbers — is keyed by its full text.
    retained = {item["run_id"]: item.get("reason") or ""
                for item in reap.get("retained", [])}
    keys = {rid: _worktree_retention_cause_key(reason)
            for rid, reason in retained.items()}
    for rid, reason in retained.items():
        if _worktree_sweep_reported.get(rid) != keys[rid]:
            tick_log("", "worktree_retained", run=rid,
                     reason=reason[:200].replace("\n", " ").replace("\r", " "))
    _worktree_sweep_reported.clear()
    _worktree_sweep_reported.update(keys)
    for item in reap.get("removed", []):
        tick_log("", "worktree_reaped", run=item["run_id"][:8],
                 reason=(item.get("reason") or "")[:200])


# One process-wide maintenance operation shared by every scheduler entry.
# Keep its Future owned until the executor has actually finished; cancelling
# an awaiting poll must not free the slot while Git/reconciliation still runs.
_lease_sweep_future: asyncio.Future | None = None


async def _await_lease_sweep(future: asyncio.Future, *, cancelled: bool = False) -> None:
    global _lease_sweep_future
    try:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        try:
            future.result()
        except Exception:
            if not cancelled:
                raise
            logging.getLogger("aitelier.scheduler").error(
                "lease sweep failed while poll was cancelled", exc_info=True)
        if cancelled:
            raise asyncio.CancelledError
    finally:
        if future.done() and _lease_sweep_future is future:
            _lease_sweep_future = None


def _on_lease_sweep_done(future: asyncio.Future) -> None:
    """Observe an unawaited poll's worker and free ownership only when done."""
    global _lease_sweep_future
    if _lease_sweep_future is future:
        _lease_sweep_future = None
    if not future.cancelled() and future.exception() is not None:
        logging.getLogger("aitelier.scheduler").error(
            "lease sweep failed", exc_info=future.exception())


async def _sweep_ended_leases_async(*, wait: bool = True) -> None:
    global _lease_sweep_future
    if _lease_sweep_future is None:
        _lease_sweep_future = asyncio.get_running_loop().run_in_executor(
            None, _sweep_ended_leases)
        _lease_sweep_future.add_done_callback(_on_lease_sweep_done)
    if wait:
        await _await_lease_sweep(_lease_sweep_future)


async def settle_scheduler_maintenance(*, exit_error: BaseException | None = None) -> None:
    """After scheduler shutdown, drain its owned work before lifespan exits."""
    # AsyncIOScheduler.shutdown queues its actual shutdown onto the loop.
    # Cancellation at this first yield must still reach the owned worker drain.
    cancelled = False
    try:
        await asyncio.sleep(0)
    except asyncio.CancelledError:
        cancelled = True
    try:
        if _lease_sweep_future is not None:
            await _await_lease_sweep(_lease_sweep_future, cancelled=cancelled)
        elif cancelled:
            raise asyncio.CancelledError
    except asyncio.CancelledError:
        if not isinstance(exit_error, asyncio.CancelledError):
            raise
        # The lifespan's original cancellation propagates from its finally.
    except Exception:
        if exit_error is None:
            raise
        # Preserve the original lifespan error without discarding worker failure.
        logging.getLogger("aitelier.scheduler").error(
            "lease sweep failed during lifespan exit", exc_info=True)


async def _sync_status_off_the_loop(project_id: str) -> None:
    """``_sync_project_status_to_db`` in a worker thread — off the event loop.

    The mirror of `_active_projects_off_the_loop` below, for the same reason and
    the same defect. `_sync_project_status_to_db` is called from eleven points
    of the ASYNC tick, and it is not a local write: it reads the run through
    skillflow (`get_run_by_project`, `list_runs`, `_get_resolver_for_run`) and
    then `_sync_task_statuses` reads `skillflow_loop_state` on the engine's
    shared connection. Every one of those takes the engine's global lock
    (`skillflow/core.py:662 _ro` -> `with self._lock:`), which a worker thread
    holds for the whole of ITS engine call — so a slow engine call here freezes
    HTTP, SSE and `/health` along with it, exactly as measured on
    2026-11-18T11:25-11:52Z (see `_check_hung_claims`'s docstring).

    What does NOT change: the same function, the same arguments, the same order
    relative to the tick's next statement — the tick awaits this — and the same
    swallowing of its own failures (`_sync_project_status_to_db` already logs and
    returns rather than raising into a tick). Only the thread changes.
    """
    await asyncio.to_thread(_sync_project_status_to_db, project_id)


async def _active_projects_off_the_loop(**query) -> list:
    """``db.get_active_projects`` in a worker thread — off the event loop.

    This one call is the longest silence the poller ever imposes on the server,
    because of what is underneath it: the query is not a local ``runs`` scan
    only, it first asks skillflow for every ACTIVE run in four separate
    ``list_runs`` sweeps (running/paused, then completed/failed), each of which
    is a synchronous ``SELECT * FROM skillflow_runs`` on a table that grows with
    every run this host has ever executed. On the loop thread the process
    answers nothing until it returns: HTTP, SSE, /health, all of it.

    That is measured, not theoretical. The container's own watchdog
    (`core/loop_stack_watchdog.py`) captured 20 stall dumps on 2026-11-17T23:05:18Z-23:40:56Z
    in ``~/.AItelier/logs/loop-stack-dumps/``, the longest
    ``watched loop silent for 6.939s`` — and 6 of the 20 name this exact chain
    in the watched-loop section::

        apscheduler/executors/base.py:181 run_coroutine_job
        core/scheduler.py:2990 poll_and_execute
        core/db_manager.py:1170 get_active_projects
        skillflow/core.py:1836 list_runs -> .fetchall()

    `poll_and_execute` is an ASYNC apscheduler job, so everything it does
    synchronously is a stall of the whole backend; the tick's dispatch has
    always been quick and the reads around it were the part nobody had moved.

    Two things are deliberately NOT changed here:

    * the QUERY. Same method, same keyword arguments, same rows, same order —
      the caller passes them through untouched, so the selected project set is
      byte-for-byte what it was. Nothing about `get_active_projects` itself is
      touched; only the thread that calls it.
    * the event-loop-only part. `_dispatch_detached_ticks` still runs on the
      loop, because it takes per-project locks and creates asyncio tasks, and
      its no-await atomicity is what keeps two pollers from ticketing one
      project twice.

    Thread affinity is the reason this is safe at all:
    `DBManager.get_connection` opens a FRESH connection per operation and picks
    `check_same_thread` from `core.off_loop_sqlite.on_event_loop()` — i.e. from
    whether the caller is on a loop — so a call made from here opens, uses and
    closes its connection on ONE worker thread, and no connection is ever shared
    between threads. skillflow's connection is created with
    `check_same_thread=False` and guarded by its own lock, which is the boundary
    `_advance_off_the_loop` already crossed for agent steps.
    """
    return await asyncio.to_thread(db.get_active_projects, **query)


async def poll_and_execute():
    """Start a tick for every free project the cap allows, then RETURN.

    It does not wait for those ticks. It used to — `asyncio.gather` over the
    batch picked at the top of the tick — and apscheduler runs this job with
    `max_instances=1`, so the job lasted as long as the SLOWEST project in the
    batch. One ~26-minute repo gate (`_run_repo_gate`, a synchronous tool step
    inside `advance_run`) therefore made every later tick `tick_skipped`, and a
    project that became active after the batch was picked was not in it and got
    no batch of its own until the gate returned: 7 rounds dispatched at 19:10Z
    on 2026-09-22, 5 with ZERO tick lines at 19:33Z (iss-ce5d36fce9534128).

    Now each tick is a task of its own, recorded in `_detached_ticks`, and the
    next poll re-reads the active list and starts whatever is new. What the
    poller still serializes:

    * the SAME project — its per-project lock is taken HERE, at dispatch, and
      released only when its task is done (`_on_detached_tick_done`). A project
      with a tick in flight logs `locked` and is not started again;
    * the CAP — at most MAX_CONCURRENT_PROJECTS ticks in flight at once, counted
      over `_detached_ticks`, i.e. across polls. A project that is free but over
      the cap logs `at_capacity`. A long step costs one slot, not the poller.

    The job no longer owns the work, so apscheduler's shutdown — which cancels
    only the job's own future, long since done — would not reach it.
    `_cancel_detached_ticks` is registered for EVENT_SCHEDULER_SHUTDOWN for that
    reason: every in-flight tick is cancelled, and its
    `except asyncio.CancelledError` hands its claim back through
    `release_claim_on_cancel`, exactly as the gathered ticks did.

    Returns the tasks it started; the scheduler ignores that, callers that must
    wait for the work (tests) await them.
    """
    loop = asyncio.get_running_loop()

    # Maintenance owns its Future until completion; it must not own the APS
    # admission job (max_instances=1) while hundreds of retained roots are
    # checked. Lifespan shutdown still drains it before closing dependencies.
    await _sweep_ended_leases_async(wait=False)

    # Every in-flight project may be among the rows, so ask for enough to still
    # find a full cap's worth of free ones behind them.
    projects = await _active_projects_off_the_loop(
        limit=MAX_CONCURRENT_PROJECTS + len(_detached_ticks))
    if not projects:
        tick_log("", "idle")
        return []
    return _dispatch_detached_ticks(projects, loop, owner_email=None)


def _dispatch_detached_ticks(projects, loop,
                             owner_email: "str | None" = None) -> list:
    """Start a tick for every free project the cap allows, then RETURN.

    Shared by EVERY poller — `poll_and_execute` (main), `poll_and_execute_demo`
    (FIFO) and `poll_and_execute_owner` — so they admit newly active projects the
    same way instead of three divergent copies:

    * the SAME project — its per-project lock is taken HERE, at dispatch, and
      released only when its task is done (`_on_detached_tick_done`). A project
      with a tick in flight logs `locked` and is not started again; because the
      caller passes a LIST built by the poller, an in-flight project does not
      block the ones behind it;
    * the CAP — at most MAX_CONCURRENT_PROJECTS ticks in flight at once, counted
      over `_detached_ticks`, i.e. GLOBALLY across all three entry points and all
      polls. A free project over the cap logs `at_capacity`.

    No await in the loop: the check and the take are atomic with respect to every
    other poll (interval job, wake-on-confirm date jobs), all of which run on this
    same event loop.
    """
    started = []
    for p in projects:
        pid = p["project_id"]
        lock = _get_tick_lock(pid)
        if lock.locked():
            tick_log(pid, "locked")          # its tick is in flight: health
            continue
        if len(_detached_ticks) >= MAX_CONCURRENT_PROJECTS:
            tick_log(pid, "at_capacity", in_flight=len(_detached_ticks),
                     cap=MAX_CONCURRENT_PROJECTS)
            continue
        if not lock.acquire(blocking=False):
            tick_log(pid, "locked")
            continue
        task = loop.create_task(_run_skillflow_tick(pid, loop),
                                name=f"tick:{pid}")
        _detached_ticks[pid] = task
        _detached_tick_owners[pid] = owner_email
        # A done callback, not a `finally` inside the coroutine: a task
        # cancelled before its first step never enters the coroutine's body, so
        # a `finally` there would leave the lock held forever.
        task.add_done_callback(
            lambda t, pid=pid, lock=lock: _on_detached_tick_done(pid, lock, t))
        started.append(task)
    return started



def _on_detached_tick_done(project_id: str, lock: threading.Lock,
                           task: asyncio.Task) -> None:
    """Free the slot and the project; say so if the tick raised.

    A raised tick used to surface through the gathered job as apscheduler's
    EVENT_JOB_ERROR (`project=(scheduler) outcome=tick_error`). A detached task
    has no job to raise into, so the error is logged here — with the project it
    belongs to, which the job-level line never had.
    """
    if _detached_ticks.get(project_id) is task:
        del _detached_ticks[project_id]
    _detached_tick_owners.pop(project_id, None)
    lock.release()
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logging.getLogger("aitelier.scheduler").error(
            "tick for %s raised", project_id, exc_info=exc)
        tick_log(project_id, "tick_error",
                 error=str(exc)[:160].replace("\n", " "))


def _cancel_detached_ticks(_event=None,
                           owner_email: "str | None" = None) -> int:
    """Cancel in-flight ticks. Listener for EVENT_SCHEDULER_SHUTDOWN.

    Each tick's own `except asyncio.CancelledError` releases its claim; this
    only delivers the cancellation. Returns how many ticks it cancelled.

    With `owner_email`, cancel ONLY the ticks that owner's scheduler
    dispatched — stopping one per-owner scheduler must not touch another live
    owner's work. Without it (main/backend global shutdown) cancel everything.
    """
    tasks = [t for pid, t in _detached_ticks.items()
             if owner_email is None
             or _detached_tick_owners.get(pid) == owner_email]
    for t in tasks:
        loop = t.get_loop()
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            t.cancel()
        else:                            # shutdown called from another thread
            loop.call_soon_threadsafe(t.cancel)
    return len(tasks)


# ── Direct event-loop lag observation ───────────────────────────────
# `_check_hung_claims` answers "is a CLAIM stale": it runs 30 s apart, on the
# loop it is trying to supervise, and reports about a step. It cannot report
# about the loop itself — if the loop is not turning, neither is it. The
# monitor in `core/event_loop_lag` measures the gap between when a sleep on the
# loop was due and when it actually woke, which IS the time the loop spent
# blocked, and attributes it to the projects with a tick in flight (or
# `unknown`). It is one task per scheduler lifecycle, cancelled and awaited on
# shutdown, with bounded retention and rate-limited logging.


def _current_operation_attribution() -> str:
    """Name the control-plane operations genuinely in flight, or `unknown`.

    Attribution is deliberately narrow: the only operations this process can
    name from here are the detached scheduler ticks, and their project ids are
    already in the tick log. Nothing about a payload, prompt or credential is
    read. A tick whose task has already finished is filtered out, so the label
    names the context active when the lag was sampled — not a completed step and
    not a proven blocking cause. When no tick is in flight the loop was busy
    with something this monitor cannot name, so the answer is honestly
    `unknown`, not a guess. Only string ids are joined; the join is bounded.
    """
    try:
        in_flight = sorted(
            pid for pid, task in _detached_ticks.items()
            if not (isinstance(task, asyncio.Task) and task.done()))
    except Exception:                                              # noqa: BLE001
        return "unknown"
    if not in_flight:
        return "unknown"
    return "tick:" + ",".join(str(pid)[:64] for pid in in_flight[:4])


# Schedulers that already carry the lag-monitor shutdown listener, so a
# `reschedule_scheduler` (which re-runs `_add_scheduler_job` on the same
# scheduler at every settings change) does not stack one per change.
_lag_monitor_listener_on: "weakref.WeakSet[AsyncIOScheduler]" = weakref.WeakSet()


def _stop_lag_monitor(scheduler: AsyncIOScheduler) -> int:
    """Cancel the lifecycle's monitor and await teardown on its OWN loop.

    Called from the EVENT_SCHEDULER_SHUTDOWN listener for `scheduler`, and from
    `stop_scheduler`. Cancel is delivered thread-safely; the awaited `aclose`
    is always scheduled on the loop that owns the monitor, so a stop issued
    from another thread (or before the loop runs) still leaves no sampling task
    behind — the await is never attempted off its loop.
    """
    monitor = event_loop_lag.monitor_for(scheduler)
    if monitor is None:
        return 0
    task = monitor.task
    cancelled = monitor.cancel()
    if task is None or task.done():
        return cancelled
    loop = task.get_loop()
    if loop.is_closed():
        return cancelled

    def _await_close() -> None:
        loop.create_task(monitor.aclose())

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        _await_close()
    else:                            # shutdown called from another thread
        loop.call_soon_threadsafe(_await_close)
    return cancelled


async def poll_and_execute_demo():
    """Demo mode: FIFO ordering, dispatched detached like the main poller.

    It used to pick ONE FIFO project and `await _execute_skillflow_tick(...)`, and
    apscheduler runs this job with `max_instances=1`: a project inside a long step
    owned the job, and a project that became active after the pick was not in it
    and got no tick until the step returned (iss-29db2c9e/iss29db2c9e028a4c71).

    Now the tick is dispatched DETACHED, exactly like `poll_and_execute`, and the
    next poll re-reads the FIFO list and starts whatever is new. FIFO is preserved:
    `get_active_projects(fifo=True)` is still oldest-first, and a project whose
    tick is in flight is reported `locked` and skipped, so only an eligible (free)
    project runs and the cap/owner/shutdown rules are the main poller's own — see
    `_dispatch_detached_ticks`. Held/paused projects are excluded by
    `get_active_projects` itself, as before.
    """
    loop = asyncio.get_running_loop()

    await _sweep_ended_leases_async(wait=False)

    projects = await _active_projects_off_the_loop(
        fifo=True, limit=MAX_CONCURRENT_PROJECTS + len(_detached_ticks))
    if not projects:
        return []
    return _dispatch_detached_ticks(projects, loop, owner_email=None)


async def poll_and_execute_owner(owner_email: str):
    """Same as `poll_and_execute`, scoped to ONE user's projects.

    Detached for the same reason as `poll_and_execute`/`poll_and_execute_demo`:
    the per-owner job runs with `max_instances=1`, so awaiting the tick let one
    long step in one of this owner's projects starve every later one. The owner
    scope is unchanged — `get_active_projects(owner_email=...)` still filters, so
    an owner's poller never advances another owner's project.
    """
    loop = asyncio.get_running_loop()

    await _sweep_ended_leases_async(wait=False)

    projects = await _active_projects_off_the_loop(
        owner_email=owner_email,
        limit=MAX_CONCURRENT_PROJECTS + len(_detached_ticks))
    if not projects:
        return []
    return _dispatch_detached_ticks(projects, loop, owner_email=owner_email)



# ── Scheduler management ────────────────────────────────────────────

def _get_default_settings() -> dict:
    """Read scheduler settings from DB, with defaults."""
    try:
        settings = db.get_scheduler_settings()
        return settings if settings else {"scheduler_type": "interval", "scheduler_interval": 5}
    except Exception:
        return {"scheduler_type": "interval", "scheduler_interval": 5}


def start_scheduler(demo: bool = False, owner_email: str = None):
    """Start the APScheduler for the CLI backend (single-user).

    P0-1: guarded by a cross-process advisory lock. If another uvicorn worker
    already runs the scheduler, this returns a no-op handle instead of starting
    a second competing scheduler (which would race and corrupt runs).
    """
    global _scheduler_instance
    if not owner_email and not _acquire_scheduler_lock():
        import logging
        logging.getLogger("aitelier.scheduler").warning(
            "Another worker already holds the scheduler lock; not starting a "
            "second scheduler in this process. Run the API with --workers 1 to "
            "avoid this — only the process holding the scheduler's advisory "
            "file lock runs a scheduler; this one gets a no-op handle."
        )
        return _NoopScheduler()
    settings = _get_default_settings()
    scheduler = AsyncIOScheduler()
    _add_scheduler_job(scheduler, settings, owner_email=owner_email, demo=demo)
    scheduler.start()
    if owner_email:
        _user_scheduler_map[owner_email] = scheduler
    else:
        _scheduler_instance = scheduler
    return scheduler


class _NoopScheduler:
    """Stand-in returned when this worker did not win the scheduler lock.

    Quacks like the bits of AsyncIOScheduler that lifespan/shutdown touch so
    callers don't need to special-case it.
    """
    running = False

    def shutdown(self, wait: bool = False):
        pass

    def get_jobs(self):
        return []


def start_user_scheduler(owner_email: str, settings: dict):
    """Start a per-user scheduler."""
    sched = AsyncIOScheduler()
    _add_scheduler_job(sched, settings, owner_email=owner_email)
    sched.start()
    _user_scheduler_map[owner_email] = sched
    return sched


def stop_scheduler(owner_email: str = None):
    """Shut down a scheduler, tearing down its lag monitor with it."""
    if owner_email:
        sched = _user_scheduler_map.pop(owner_email, None)
    else:
        global _scheduler_instance
        sched = _scheduler_instance
        _scheduler_instance = None
    if sched and sched.running:
        try:
            _stop_lag_monitor(sched)
        except Exception:                                          # noqa: BLE001
            pass
        sched.shutdown(wait=False)


def reschedule_scheduler(scheduler: AsyncIOScheduler, settings: dict = None,
                         owner_email: str = None, demo: bool = False):
    """Remove old jobs and re-add with new settings."""
    if settings is None:
        settings = _get_default_settings()
    if scheduler and scheduler.running:
        for job in scheduler.get_jobs():
            scheduler.remove_job(job.id)
        _add_scheduler_job(scheduler, settings, owner_email=owner_email, demo=demo)


# Schedulers that already carry the `_cancel_detached_ticks` shutdown listener.
# `reschedule_scheduler` runs `_add_scheduler_job` again on the SAME scheduler
# at every settings change, and apscheduler keeps every listener it is given, so
# without this each change attached one more.
_shutdown_listener_on: "weakref.WeakSet[AsyncIOScheduler]" = weakref.WeakSet()


def _add_scheduler_job(scheduler: AsyncIOScheduler, settings: dict,
                       owner_email: str = None, demo: bool = False):
    """Add a poll_and_execute job based on settings dict."""
    if demo:
        job_func = poll_and_execute_demo
    elif owner_email:
        # A partial of the coroutine function, not a plain lambda returning the
        # coroutine: apscheduler treats a SYNCHRONOUS callable as a sync job,
        # and its default executor would return the unawaited coroutine object
        # — the owner's projects would never be polled. `functools.partial`
        # over a coroutine function is exactly what apscheduler's
        # `iscoroutinefunction_partial` recognizes.
        job_func = functools.partial(poll_and_execute_owner, owner_email)
    else:
        job_func = poll_and_execute
    scheduler_type = settings.get("scheduler_type", "interval")

    if scheduler_type == "cron":
        cron_expr = settings.get("scheduler_cron", "")
        if cron_expr:
            parts = cron_expr.split()
            scheduler.add_job(
                job_func, 'cron',
                minute=parts[0], hour=parts[1], day=parts[2],
                month=parts[3], day_of_week=parts[4],
            )
    else:
        interval = int(settings.get("scheduler_interval", 5))
        scheduler.add_job(
            job_func, 'interval', seconds=interval,
            misfire_grace_time=60,  # first tick may run a full LLM call (~30s)
            max_instances=1,  # one poll at a time. poll_and_execute returns once
                              # it has dispatched, so it no longer holds this while
                              # a step runs; same-run exclusion (SF-5: wake-on-confirm +
                              # interval both hitting advance_run caused version
                              # conflicts) is the per-project lock's job
        )

    # Hung-step detection: its own periodic job, so neither the poll nor a tick
    # waiting on a hung LLM call delays it.  Lightweight (only SQL queries), so
    # a 30 s interval is safe.
    scheduler.add_job(
        _check_hung_claims, 'interval', seconds=30,
        max_instances=1,
    )

    # Provider quota (core.usage_status): the main scheduler only, so per-owner and demo
    # schedulers never poll a second time; a fixed id keeps one job across reschedules.
    if owner_email is None and not demo:
        from datetime import timezone as _tz
        from core import usage_status
        scheduler.add_job(
            usage_status.poll_job, 'interval', seconds=usage_status.POLL_SECONDS,
            id='usage_status_poll', replace_existing=True, max_instances=1,
            next_run_time=datetime.now(_tz.utc),
        )

    try:
        from apscheduler.events import (
            EVENT_JOB_ERROR, EVENT_JOB_MISSED, EVENT_JOB_MAX_INSTANCES,
        )
        scheduler.add_listener(
            log_job_event,
            EVENT_JOB_ERROR | EVENT_JOB_MISSED | EVENT_JOB_MAX_INSTANCES,
        )
    except Exception:
        pass
    # EVERY poller dispatches DETACHED ticks that outlive the job that started
    # them, so the shutdown that used to cancel them by cancelling the job no
    # longer does — the demo and per-owner jobs included, not just
    # `poll_and_execute`. See `poll_and_execute` and `_dispatch_detached_ticks`.
    if scheduler not in _shutdown_listener_on:
        from apscheduler.events import EVENT_SCHEDULER_SHUTDOWN
        # A per-owner scheduler cancels only the ticks IT dispatched; the
        # main/backend scheduler (owner_email=None) cancels them all.
        scheduler.add_listener(
            functools.partial(_cancel_detached_ticks, owner_email=owner_email),
            EVENT_SCHEDULER_SHUTDOWN)
        _shutdown_listener_on.add(scheduler)
    if scheduler not in _lag_monitor_listener_on:
        # One lag monitor per scheduler lifecycle, torn down with it. See the
        # module section above `_stop_lag_monitor`.
        from apscheduler.events import EVENT_SCHEDULER_SHUTDOWN

        def _on_shutdown_stop_lag(_event=None, _sched=scheduler):
            _stop_lag_monitor(_sched)
        scheduler.add_listener(_on_shutdown_stop_lag, EVENT_SCHEDULER_SHUTDOWN)
        _lag_monitor_listener_on.add(scheduler)
    event_loop_lag.start_monitor(scheduler,
                                 attribution=_current_operation_attribution)




# ── Wake-on-confirm hook ──────────────────────────────────────────
# Patch SkillFlow.confirm_step once at import time so that any step completion
# wakes the scheduler immediately instead of waiting for the next interval.
# This is the FW-4 fix: without this, the 5s default interval still costs up
# to 5s of dead air between steps when an agent finishes mid-tick.
def _patch_skillflow_wake():
    try:
        from skillflow.core import SkillFlow
    except Exception:
        return
    if getattr(SkillFlow.confirm_step, "_aitelier_wake_patched", False):
        return  # idempotent: already patched in this process
    _orig_confirm = SkillFlow.confirm_step

    def _confirm_with_wake(self, token, result):
        try:
            _orig_confirm(self, token, result)
        finally:
            try:
                wake_scheduler()
            except Exception:
                pass

    _confirm_with_wake._aitelier_wake_patched = True
    SkillFlow.confirm_step = _confirm_with_wake


_patch_skillflow_wake()
