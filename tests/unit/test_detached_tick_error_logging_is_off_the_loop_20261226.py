"""A raising detached scheduler tick must not render its traceback on the loop.

`_on_detached_tick_done` is an asyncio task done callback, so it runs on the
event loop. It used to call:

    logging.getLogger("aitelier.scheduler").error(
        "tick for %s raised", project_id, exc_info=exc)

The production root handler is a `RichHandler(rich_tracebacks=True)` installed
by FastMCP `configure_logging` (api.mcp_router.MCPEndpoint / api.state_only).
Rendering a long chained traceback through rich/pygments is synchronous CPU
inside `Handler.emit`, and on 2026-12-26 it froze the event loop 1.46-2.24 s per
raising tick (watchdog dump
`loop-stack-20261226T013253.660851Z-p7-1.log`, watched-loop leaf
`_on_detached_tick_done -> logger.error -> rich/logging.py -> rich/syntax.py ->
pygments get_tokens_unprocessed`).

The handler below is the production shape made deterministic: a logging
handler on `aitelier.scheduler` that formats the full chained traceback and
then holds its emitting thread for `HANDLER_S` (the rendering cost, in
miniature). While it is inside `emit`, a heartbeat coroutine on the event loop
records monotonic timestamps.

  * Pre-fix (base 160967be): the done callback calls the handler inline, so the
    loop is inside `Logger.error -> Handler.emit` for the whole `HANDLER_S`;
    measured on that tree, 0 heartbeats landed between `emit` start and end
    while the handler blocked for 503 ms, and the test failed on
    `beats_inside >= MIN_BEATS_INSIDE` (exit 1).
  * Fixed: the handler runs on the scheduler error writer thread while the loop
    keeps beating — measured on this tree, 49 heartbeats landed inside a
    501.9 ms emit — and the record, tick_error line, slot/lock release and
    absence of an asyncio unhandled-exception report are all unchanged.

The heartbeat count is the assertion, not a timing sleep: a blocked loop
records no beats at all, while a responsive loop records many independent
monotonic observations inside the handler's own measured start/end window.
"""

import asyncio
import gc
import logging
import threading
import time
import uuid

from core import scheduler as sc

# How long the deterministic stand-in for Rich traceback rendering blocks its
# emitting thread. Long enough for dozens of loop beats; short enough to keep
# the suite cheap.
HANDLER_S = 0.5
# One heartbeat every 10 ms -> ~50 opportunities inside HANDLER_S.
BEAT_S = 0.01
# A blocked loop records 0. Requiring 5 still proves the loop ran throughout
# the handler while tolerating scheduling noise on a busy 2-CPU box.
MIN_BEATS_INSIDE = 5
# Bounded waits for asynchronous hand-off/emission, not performance budgets.
WAIT_S = 10.0


class _BlockingTracebackHandler(logging.Handler):
    """A synchronous handler whose emit is as expensive as Rich's rendering.

    It really formats `record` (including the full exception chain, via the
    standard Formatter path every logging handler uses) and then spends
    `HANDLER_S` inside `emit` — the exact shape of production's
    `RichHandler(rich_tracebacks=True)` formatting cost, made deterministic.
    """

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.records: list[logging.LogRecord] = []
        self.formatted: list[str] = []
        self.emit_thread: int | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.started = threading.Event()
        self.finished = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.emit_thread = threading.get_ident()
        self.started_at = time.monotonic()
        self.started.set()
        try:
            self.formatted.append(self.format(record))
            time.sleep(HANDLER_S)
        finally:
            self.finished_at = time.monotonic()
            self.finished.set()


def _long_chained_exception():
    """A long exception chain: what makes Rich traceback rendering expensive."""
    exc: BaseException = RuntimeError("root cause of the detached tick failure")
    for i in range(48):
        try:
            raise ValueError(f"provider hop {i}: upstream returned HTTP 503") from exc
        except ValueError as e:
            exc = e
    return exc


async def test_raising_detached_tick_error_is_logged_off_the_event_loop(
        monkeypatch, tmp_path):
    pid = f"detached-err-{uuid.uuid4().hex[:8]}"
    boom = _long_chained_exception()

    monkeypatch.setattr(sc, "_tick_locks", {})
    monkeypatch.setattr(sc, "_detached_ticks", {})

    # A real tick log file, so the preserved `tick_error` line can be read.
    tick_log_path = tmp_path / "scheduler_ticks.log"
    tick_logger = logging.getLogger(f"test.detached-error.tick.{pid}")
    tick_logger.propagate = False
    tick_logger.setLevel(logging.INFO)
    tick_log_handler = logging.FileHandler(tick_log_path, encoding="utf-8")
    tick_log_handler.setFormatter(
        logging.Formatter("%(message)s"))
    tick_logger.addHandler(tick_log_handler)
    monkeypatch.setattr(sc, "_tick_logger", tick_logger)

    sched_logger = logging.getLogger("aitelier.scheduler")
    handler = _BlockingTracebackHandler()
    sched_logger.addHandler(handler)
    monkeypatch.setattr(sched_logger, "level", logging.ERROR)
    monkeypatch.setattr(sched_logger, "disabled", False)

    async def raising_tick(project_id, loop):
        await asyncio.sleep(0)
        raise boom

    monkeypatch.setattr(sc, "_run_skillflow_tick", raising_tick)

    loop = asyncio.get_running_loop()
    loop_reported: list[str] = []
    old_exception_handler = loop.get_exception_handler()
    loop.set_exception_handler(
        lambda _loop, ctx: loop_reported.append(str(ctx.get("message"))))

    beats: list[float] = []
    stop_beating = asyncio.Event()

    async def heartbeat():
        while not stop_beating.is_set():
            beats.append(time.monotonic())
            await asyncio.sleep(BEAT_S)

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        # Ensure the heartbeat coroutine is actually running before the tick.
        deadline = time.monotonic() + WAIT_S
        while len(beats) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(BEAT_S)
        assert len(beats) >= 2, "heartbeat never started"

        started = sc._dispatch_detached_ticks([{"project_id": pid}], loop)
        assert len(started) == 1, started
        await asyncio.wait(started, timeout=WAIT_S)

        # Drive done callbacks and allow the off-loop logger to finish. On the
        # pre-fix tree the done callback itself blocks here for HANDLER_S.
        deadline = time.monotonic() + WAIT_S
        while time.monotonic() < deadline:
            await asyncio.sleep(0.01)
            if handler.finished.is_set() and not sc._detached_ticks:
                break
        # Let any asyncio unhandled-task-exception report surface.
        del started
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0)
    finally:
        stop_beating.set()
        if not heartbeat_task.done():
            heartbeat_task.cancel()
        try:
            await heartbeat_task
        except (asyncio.CancelledError, Exception):
            pass
        drain = getattr(sc, "_drain_scheduler_error_log", None)
        if drain is not None:
            drain(timeout=WAIT_S)
        sched_logger.removeHandler(handler)
        tick_log_handler.close()
        loop.set_exception_handler(old_exception_handler)

    # ── preserved behaviour ─────────────────────────────────────────────
    matching = [r for r in handler.records
                if r.name == "aitelier.scheduler" and pid in r.getMessage()]
    assert matching, (
        "no ERROR record landed on logger aitelier.scheduler naming the "
        f"project {pid}; got {handler.records}")
    record = matching[0]
    assert record.levelno == logging.ERROR, record
    assert record.exc_info is not None, "the record lost its traceback"
    assert record.exc_info[1] is boom, (
        "the record must carry the original exception object as exc_info")
    assert record.exc_info[0] is type(boom), record.exc_info
    assert handler.finished.is_set(), "the logging handler never ran"

    lines = (tick_log_path.read_text(encoding="utf-8").splitlines()
             if tick_log_path.exists() else [])
    tick_error = [ln for ln in lines
                  if f"project={pid} " in ln and "outcome=tick_error" in ln]
    assert len(tick_error) == 1, f"tick_error lines={lines}"
    assert "upstream returned HTTP 503" in tick_error[0], tick_error
    assert not sc._detached_ticks, "the raising tick still holds a cap slot"
    assert not sc._tick_locks[pid].locked(), "the raising tick still holds its lock"
    assert not loop_reported, (
        f"asyncio reported an unhandled exception: {loop_reported}")

    # ── the regression witness: the loop kept turning DURING emit ───────
    assert handler.started_at is not None and handler.finished_at is not None
    beats_inside = [t for t in beats
                    if handler.started_at < t < handler.finished_at]
    observed_span_ms = (handler.finished_at - handler.started_at) * 1000
    assert len(beats_inside) >= MIN_BEATS_INSIDE, (
        "the event loop was blocked inside the synchronous traceback-rendering "
        f"handler: {len(beats_inside)} heartbeat(s) landed between emit start "
        f"and end (required >= {MIN_BEATS_INSIDE}) while the handler blocked "
        f"its thread for {observed_span_ms:.0f} ms. Pre-fix this is 0 beats "
        "and the loop stalls for the whole handler cost.")
    assert handler.emit_thread != threading.get_ident(), (
        "the expensive logging handler ran on the event-loop thread")
