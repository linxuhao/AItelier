"""A cancellation delivered at the claim's own await must hand the claim back.

Drives the shared detached-tick dispatch (`_dispatch_detached_ticks`, what
`poll_and_execute` uses) over a real SkillFlow claim row. Moved here from
test_owner_stop_isolates_only_that_owner.py when the per-owner and demo
schedulers were removed; the property is the poller's, not the owner's.
"""

import asyncio
import logging
import threading
import time
import uuid

import pytest
from skillflow import PipelineGraph, SkillFlow

from core import scheduler as sc

# The bounded wait for a claim handback to become OBSERVABLE: a cancellation is
# the TRIGGER, and the handback it performs is a database write, so a row that
# asserts a fact about the claim ROW must wait for the row to say so rather than
# sampling the instant the trigger returned. Bounded, so a product that really
# never releases still makes the row RED (after this long) instead of hanging.
_RELEASE_TIMEOUT_S = 10.0
_POLL_S = 0.02


async def _awaited(read, predicate):
    """Poll `read()` until `predicate(value)`, bounded; return the last value.

    A witness waits for the observation it measures. The deadline is a ceiling,
    never the verdict: what the caller asserts afterwards is still a fact about
    the product, and when it never becomes true the row fails on the value the
    poll last saw, naming the wait it gave up on.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _RELEASE_TIMEOUT_S
    value = read()
    while not predicate(value):
        if loop.time() >= deadline:
            break
        await asyncio.sleep(_POLL_S)
        value = read()
    return value


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated poller state, a mutable active-project list, a real tick log."""
    monkeypatch.setattr(sc, "_tick_locks", {})
    monkeypatch.setattr(sc, "_tick_last_stuck", {})
    monkeypatch.setattr(sc, "_detached_ticks", {})
    monkeypatch.setattr(sc, "_sweep_ended_leases", lambda: None)
    monkeypatch.setattr(sc, "_sweep_ended_leases_async",
                        lambda *, wait=True: asyncio.sleep(0))
    monkeypatch.setattr(sc, "_lease_sweep_future", None)
    monkeypatch.setattr(sc, "_scheduler_instance", None)   # no wake date jobs

    class Env:
        pass
    e = Env()
    e.active = []           # active project ids
    e.paused = set()        # "held/paused" rows the query must exclude

    def fake_active(owner_email=None, fifo=False, limit: int = 4):
        return [{"project_id": p} for p in e.active if p not in e.paused][:limit]

    monkeypatch.setattr(sc.db, "get_active_projects", fake_active)
    monkeypatch.setattr(sc.db, "get_next_active_project",
                        lambda owner_email=None, fifo=False: (
                            fake_active(owner_email=owner_email, fifo=fifo) or [None])[0])

    # The real tick_log, writing to a file of this test's own.
    log_path = tmp_path / "scheduler_ticks.log"
    lg = logging.getLogger(f"test.tick.{uuid.uuid4().hex}")
    lg.propagate = False
    lg.setLevel(logging.INFO)
    h = logging.FileHandler(log_path, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s",
                                     datefmt="%Y-%m-%dT%H:%M:%SZ"))
    lg.addHandler(h)
    monkeypatch.setattr(sc, "_tick_logger", lg)

    t0 = time.monotonic()
    timeline: list[tuple[float, str, str]] = []
    real_tick_log = sc.tick_log

    def spy(project_id, outcome, **detail):
        timeline.append((time.monotonic() - t0, project_id, outcome))
        real_tick_log(project_id, outcome, **detail)
    monkeypatch.setattr(sc, "tick_log", spy)

    e.log_path, e.timeline, e.t0 = log_path, timeline, t0
    e.lines_for = lambda pid: [ln for ln in log_path.read_text().splitlines()
                               if f"project={pid} " in ln]
    yield e
    h.close()


def _work_graph():
    return PipelineGraph._from_dict({
        "name": "claim_await_work_t", "begin": "a",
        "end_conditions": {"combinator": "or", "conditions": [
            {"type": "step_complete", "step": "a"}]},
        "steps": [{"id": "a", "step_type": "agent", "agent_config": "x",
                   "timeout_seconds": 60}],
    })


def _real_sf(tmp_path):
    sf = SkillFlow(str(tmp_path / "sf.db"),
                   workspace_base=str(tmp_path / "ws"),
                   projects_base=str(tmp_path / "proj"))
    sf.register_agent_config("x", model="m")
    return sf


def _wire_real_tick(monkeypatch, sf, runs, execute):
    """Everything below `_run_skillflow_tick` is real except the LLM call."""
    monkeypatch.setattr(sc, "get_skillflow", lambda: sf)
    monkeypatch.setattr(sc, "_get_or_create_skillflow_run", lambda pid: runs.get(pid))
    monkeypatch.setattr(sc, "_sync_project_status_to_db", lambda pid: None)
    monkeypatch.setattr(sc, "_get_event_bus", lambda: None)

    class _Runner:
        def __init__(self, **kw):
            pass

        async def execute(self, claimed):
            return await execute(claimed)
    import aitelier.runner
    monkeypatch.setattr(aitelier.runner, "AgentStepRunner", _Runner)


def _row(sf, run_id):
    """The one step row of `run_id` as a dict (None when there is no row)."""
    with sf._lock:
        found = sf._conn.execute(
            "SELECT id, status, retry_count, release_count, version "
            "FROM skillflow_steps WHERE run_id = ?", (run_id,)).fetchone()
    return None if found is None else dict(found)


async def test_a_cancel_delivered_at_the_claim_await_hands_the_claim_back(
        env, monkeypatch, tmp_path):
    """A cancellation that lands on the claim's own await must hand the claim back.

    The deterministic counterpart of the pair row's 1-in-10 race. The claim is
    committed by the WORKER THREAD of `asyncio.to_thread(sf.claim_next_step,
    run_id)`, and the tick only binds the token once that hop resolves back onto
    the loop. A scheduler shutdown can cancel the tick in between
    (`AsyncIOScheduler.shutdown` defers its own event through
    `call_soon_threadsafe`, so it can beat the tick's resumption), and the
    CancelledError is then delivered at that await — OUTSIDE the `try:` around
    `runner.execute` whose `except asyncio.CancelledError` calls
    `release_claim_on_cancel`. Before the fix (iss-46fde53a9f2d4211) the tick
    died there and the row stayed `claimed` / `release_count 0` for good: the
    reaper refuses a claim whose owner process is alive, and the owner is this
    server.

    This row does not sample that race, it enters the window by construction:
    the claim worker is parked AFTER the commit, the cancellation is delivered
    while it is still parked, and the unpark is queued on the loop BEHIND the
    tick's own cancellation callback — so the order (cancel delivered first,
    worker returns second) is fixed by the loop's FIFO ready queue, not by
    timing. What it then asserts is the product fact: `pending`,
    `release_count 1`, `retry_count 0`, and `release_claim` called on exactly
    the row the worker committed.
    """
    sf = _real_sf(tmp_path)
    sf.register_graph(_work_graph())
    pid = f"alice-{uuid.uuid4().hex[:6]}"
    run_id = sf.get_or_create_run("claim_await_work_t", pid, {})
    sf.start_run(run_id)
    env.active.append(pid)

    released = []
    engine_release = sf.release_claim

    def release_spy(token, reason):
        # Delegate to the real engine: what this row asserts is the ROW it
        # produces, plus which token it was produced from.
        result = engine_release(token, reason)
        released.append((getattr(token, "step_instance_id", None), reason,
                         result))
        return result
    monkeypatch.setattr(sf, "release_claim", release_spy, raising=False)

    reached_runner = []

    async def execute(claimed):
        # Reaching the runner means the tick resumed with its token, so the
        # cancellation did NOT land in the claim's commit window — this row
        # would then be witnessing the ordinary execute-block handback instead.
        # Recorded rather than raised: a raise inside a detached tick is only
        # logged, so the row asserts on this afterwards.
        reached_runner.append(claimed)
        await asyncio.Event().wait()          # an agent step that never ends
    _wire_real_tick(monkeypatch, sf, {pid: run_id}, execute)

    loop = asyncio.get_running_loop()
    committed = asyncio.Event()       # set from the worker thread, loop-side wait
    let_go = threading.Event()        # the only thing that unparks the worker
    worker: dict = {}
    engine_claim = sf.claim_next_step

    def claim_then_park(rid):
        worker["thread"] = threading.get_ident()
        result = engine_claim(rid)
        worker["committed"] = True
        loop.call_soon_threadsafe(committed.set)
        # The window: the row is already `claimed`, and this tick has not
        # resumed with the token. Parked on a threading.Event, not a sleep, so
        # the test decides when — and how — the window closes.
        if not let_go.wait(timeout=_RELEASE_TIMEOUT_S * 2):
            raise AssertionError("the test never released the claim worker")
        worker["returned"] = True
        return result
    monkeypatch.setattr(sf, "claim_next_step", claim_then_park, raising=False)

    task = None
    try:
        started = sc._dispatch_detached_ticks([{"project_id": pid}], loop)
        assert len(started) == 1, started
        task = sc._detached_ticks[pid]

        await asyncio.wait_for(committed.wait(), timeout=5.0)
        at_commit = _row(sf, run_id)
        assert at_commit is not None, "the claim committed no step row"
        assert at_commit["status"] == "claimed", at_commit
        assert worker.get("thread") != threading.get_ident(), (
            "the claim did not cross a thread hop, so this row tests nothing")
        assert not worker.get("returned"), (
            "the worker already returned the token to the tick; the "
            "cancellation would land after the window")

        task.cancel()
        # Queued on the same loop, i.e. FIFO AFTER the wakeup `task.cancel()`
        # just enqueued: the tick is cancelled first (that is the window), the
        # worker is let go second. Deterministic, not a race.
        loop.call_soon(let_go.set)

        done, pending = await asyncio.wait([task], timeout=_RELEASE_TIMEOUT_S)
        assert done and task.cancelled(), (
            f"the cancelled tick did not finish: done={done} pending={pending}")
        assert not reached_runner, (
            "the cancelled tick reached the runner, so the cancellation did "
            "not land in the claim's commit window and this row is not "
            "witnessing it")

        after = await _awaited(
            lambda: _row(sf, run_id),
            lambda row: row["status"] == "pending" and row["release_count"] == 1)
        assert after["status"] == "pending", (
            "a cancellation delivered at the claim await stranded the claim "
            f"(waited {_RELEASE_TIMEOUT_S:g}s): {after}")
        assert after["retry_count"] == 0, (
            f"retry budget charged for a cancellation: {after}")
        assert after["release_count"] == 1, (
            f"not released via release_claim: {after}")
        assert released, (
            "release_claim was never called for the claim committed in the "
            f"cancelled tick's window: {after}")
        for instance, reason, _result in released:
            assert instance == at_commit["id"], (
                f"release_claim was called on another row ({at_commit['id']} "
                f"committed): {released}")
            assert "cancel" in reason.lower(), (
                f"released for a reason that is not a cancellation: {reason!r}")
    finally:
        let_go.set()                  # never leave the claim worker parked
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.wait([task], timeout=_RELEASE_TIMEOUT_S)

