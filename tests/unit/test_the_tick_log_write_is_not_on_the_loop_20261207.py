"""A slow tick-log write must not park the backend.

`tick_log()` is called from the 5-second apscheduler job ON the event loop (and
from every detached tick), so whatever it does synchronously happens where HTTP
requests, the SSE stream and /health are served. It used to attach a
`RotatingFileHandler` to that logger directly, which made every tick's `write(2)`
a loop stall. Measured, not hypothetical: the watchdog captured a 26.181s stall
on 2026-12-03 whose watched-loop leaf was `core/scheduler.py` -> logging flush.

The witness makes the destination handler take 0.4 s to emit — the shape of that
stall in miniature — and asks three things about the same call:

  * `tick_log()` returned in under 0.15 s, i.e. it did NOT wait for the write;
  * the line was NOT on disk yet when it returned, which can only be true if the
    write is happening on another thread; and
  * the line IS there once the writer drains, so leaving the loop did not mean
    losing the record.

The timing assertion is BEST OF THREE attempts, and the retry is for scheduler
noise, not to loosen the bound: this test's own host is a busy 2-CPU box, and a
single 150 ms window can be lost to something that has nothing to do with the
change. The repo's neighbour test
(tests/unit/test_tick_does_not_block_the_loop_20261118.py) answers the same
shape the same way. The bound is untouched, so the teeth are: against the
pre-change code (handler attached inline) EVERY attempt measures ~400 ms, and
the best of three is 2.7x over the 150 ms budget — still red, and red on the
first assertion. The two non-timing assertions are properties, not timings, so
they are checked on the selected attempt as they are.

Only the duration of the emit is a stub. The destination is the production
`RotatingFileHandler` (same class, same rotation bounds, same encoding) writing
a real file, and the drain used here is the one the process uses at exit.
"""

import atexit
import logging
import logging.handlers
import time

import pytest

from core import scheduler as sc

# The write the tick log must not wait for. Long next to any plausible enqueue,
# short enough to keep the suite cheap.
BLOCK_S = 0.4
# The budget: the loop may spend a fraction of the write, not the write. A third
# of it, so a regression is unmistakable even with scheduling noise on a busy
# 2-CPU box, and an enqueue (~microseconds) is orders of magnitude under it.
BUDGET_S = 0.15
# Attempts, best-of. Three, for the same reason the neighbour test uses three:
# a stalled loop is deterministic (~the whole write), a busy box is not, so
# re-measure a false red instead of reporting one. A regression still fails
# every single attempt.
ATTEMPTS = 3

LINE = "project=loop-witness outcome=executed step=5_review"


class _SlowRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """The real destination — it really writes — made slow the way a disk is.

    Bound to the real class at import time, so installing this where
    `_get_tick_logger` looks for `RotatingFileHandler` keeps every other
    property of the destination (rotation bounds, encoding, the file itself)
    exactly as production has it.

    The sleep comes FIRST on purpose: it is what makes "the record was not on
    disk when `tick_log` returned" a deterministic observation rather than a
    race with a writer that had already finished.
    """

    def emit(self, record):
        time.sleep(BLOCK_S)
        super().emit(record)


def _reset_pipeline(monkeypatch, tmp_path):
    """Start from nothing, so the wiring under test is THIS test's.

    pytest is one process and the suite has already imported the scheduler; a
    production pipeline (or an earlier test's) may well be live, so both module
    globals are cleared. `raising=False` because the names being cleared only
    exist in the version that has a writer thread — on the old code this must
    still get as far as the measurement.

    A live pipeline is DRAINED before it is dropped: clearing the globals alone
    would leak its writer thread and its open stream per attempt (three per run
    here), which cannot corrupt a measurement but is not something a test should
    leave behind.
    """
    drain = getattr(sc, "_drain_tick_log", None)
    if drain is not None and getattr(sc, "_tick_listener", None) is not None:
        drain()                    # stop the previous writer, in order
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path))     # never ~/.AItelier
    monkeypatch.setattr(sc, "_tick_logger", None, raising=False)
    monkeypatch.setattr(sc, "_tick_listener", None, raising=False)


def _bare_tick_logger(monkeypatch):
    """Give the builder a handler-free logger — called at CALL time on purpose.

    pytest 9's logging plugin attaches a capture handler to every NON-propagating
    logger when a test phase starts (to catch records that will never reach the
    root logger), and the tick logger is one by design — it sets
    `propagate = False`. `_get_tick_logger` only wires its pipeline onto a bare
    logger, so that foreign handler has to be gone when it runs: clearing it in
    the fixture is too early (the call phase attaches afterwards), clearing it at
    the top of the test body is not. The original list is restored at teardown,
    so pytest still finds its own handler where it left it.
    """
    monkeypatch.setattr(logging.getLogger("aitelier.scheduler.tick"), "handlers",
                        [], raising=False)


def _drain_and_close():
    """Drain the writer the way the process does at exit, then detach it.

    `_drain_tick_log` is the atexit hook; calling it here is the same mechanism,
    so the durability assertion below is about shutdown rather than about a
    test-only flush helper.
    """
    listener = getattr(sc, "_tick_listener", None)     # the writing side
    drain = getattr(sc, "_drain_tick_log", None)
    if drain is not None:
        drain()                                        # drains, then joins
    for h in getattr(listener, "handlers", ()):         # the destination file
        h.close()
    lg = getattr(sc, "_tick_logger", None)
    if lg is not None:
        for h in list(lg.handlers):
            lg.removeHandler(h)     # not closed: pytest may still own one


@pytest.fixture
def tick_file(tmp_path, monkeypatch):
    """A fresh tick-log pipeline whose destination blocks for BLOCK_S."""
    _reset_pipeline(monkeypatch, tmp_path)
    monkeypatch.setattr(logging.handlers, "RotatingFileHandler",
                        _SlowRotatingFileHandler)
    log_file = tmp_path / "logs" / "scheduler_ticks.log"
    try:
        yield log_file
    finally:
        _drain_and_close()


def _written(log_file):
    return log_file.read_text(encoding="utf-8") if log_file.exists() else ""


def _one_attempt(log_file, monkeypatch):
    """One fresh pipeline, one `tick_log()` call, then drain.

    Returns `(elapsed, on_disk_at_return, landed)`. The pipeline is rebuilt per
    attempt so each measurement is the same measurement — an attempt that was
    slow for reasons outside this test must not contaminate the next one, and
    the file is emptied for the same reason.
    """
    _reset_pipeline(monkeypatch, log_file.parent.parent)   # tmp_path of the test
    _bare_tick_logger(monkeypatch)
    if log_file.exists():
        log_file.unlink()
    started = time.monotonic()
    sc.tick_log("loop-witness", "executed", step="5_review")
    elapsed = time.monotonic() - started
    on_disk_at_return = LINE in _written(log_file)
    _drain_and_close()                 # the drain the process does at exit
    return elapsed, on_disk_at_return, LINE in _written(log_file)


def test_tick_log_returns_without_waiting_for_the_write(
        tick_file, monkeypatch):
    """The one assertion the whole change exists for."""
    attempts = [_one_attempt(tick_file, monkeypatch) for _ in range(ATTEMPTS)]
    report = "; ".join(f"attempt {i + 1}: {a[0] * 1000:.0f} ms"
                       for i, a in enumerate(attempts))
    elapsed, on_disk_at_return, landed = min(attempts, key=lambda a: a[0])

    assert elapsed < BUDGET_S, (
        f"tick_log() spent {elapsed * 1000:.0f} ms on the event loop while the "
        f"destination handler was writing for {BLOCK_S * 1000:.0f} ms (budget "
        f"{BUDGET_S * 1000:.0f} ms, best of {ATTEMPTS}). That is the 26.181s "
        f"write(2) of loop-stack-20261203, in miniature: every HTTP request, "
        f"the SSE stream and /health wait this long. {report}")
    assert not on_disk_at_return, (
        "tick_log() returned with the line already on disk — the write "
        "happened on the caller's thread, so the loop paid for it")
    assert landed, (
        "the record never reached the file once the writer drained: leaving "
        f"the loop must not mean losing the line. {report}")


def test_the_records_still_land_in_emission_order(tick_file, monkeypatch):
    """One queue, one writer: the log must still read in the order it happened."""
    _bare_tick_logger(monkeypatch)
    steps = ["s0", "s1", "s2"]
    for step in steps:
        sc.tick_log("ordered", "executed", step=step)
    _drain_and_close()

    lines = [ln for ln in _written(tick_file).splitlines()
             if "outcome=executed" in ln]
    assert [ln.rsplit("step=", 1)[-1] for ln in lines] == steps, (
        f"the writer reordered the records: {lines}")


def test_the_loop_only_enqueues_and_the_destination_keeps_its_bounds(
        tmp_path, monkeypatch):
    """Structure, because the destination is deliberately not on the loop.

    The loop-side logger may carry a queue handler and nothing else — a real
    file handler on it is the stall, whatever its class is called. The
    destination that does own the file keeps `_TICK_LOG_MAX_BYTES` /
    `_TICK_LOG_BACKUPS`: moving the IO to a thread must not move the rotation
    bounds with it.
    """
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path))
    _reset_pipeline(monkeypatch, tmp_path)
    _bare_tick_logger(monkeypatch)
    registered = []
    monkeypatch.setattr(atexit, "register",
                        lambda fn, *a, **k: registered.append(fn))
    try:
        lg = sc._get_tick_logger()
        assert [type(h).__name__ for h in lg.handlers] == ["QueueHandler"], (
            f"the loop thread's logger carries {lg.handlers} — anything that "
            f"writes there writes on the loop")
        listener = getattr(sc, "_tick_listener", None)
        assert isinstance(listener, logging.handlers.QueueListener), (
            "no writer thread was started for the tick log")
        (dest,) = listener.handlers
        assert isinstance(dest, logging.handlers.RotatingFileHandler)
        assert dest.maxBytes == sc._TICK_LOG_MAX_BYTES, (
            "the destination no longer rotates at the declared bound")
        assert dest.backupCount == sc._TICK_LOG_BACKUPS, (
            "the destination no longer keeps the declared number of backups")
        assert getattr(sc, "_drain_tick_log", None) in registered, (
            "nothing drains the queue at exit: records enqueued before the "
            "process ended would be lost")
    finally:
        _drain_and_close()


def test_a_writer_that_cannot_start_never_leaves_a_queue_nobody_reads(
        tmp_path, monkeypatch):
    """The failure mode the inline version did not have — and its repair.

    Attaching the queue handler BEFORE starting the writer would, on a thread
    that refuses to start (`can't start new thread`, which a host under memory
    pressure does produce), leave the logger enqueueing into a queue with no
    reader: `tick_log()` returns success and every line is dropped — silence
    dressed as logging, where the inline path it replaced at least degraded to a
    NullHandler. So a failed start must leave no enqueueing handler behind, must
    not cache the wiring, and must heal on the next call once a thread can be
    started.
    """
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path))
    _reset_pipeline(monkeypatch, tmp_path)
    _bare_tick_logger(monkeypatch)
    real_start = logging.handlers.QueueListener.start
    log_file = tmp_path / "logs" / "scheduler_ticks.log"

    def _cannot_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(logging.handlers.QueueListener, "start", _cannot_start)
    lg = sc._get_tick_logger()
    assert not lg.handlers, (
        f"a writer that could not start left {lg.handlers} on the loop "
        f"logger: every tick would enqueue into a queue nobody reads")
    assert getattr(sc, "_tick_listener", None) is None, (
        "a listener that never started was recorded as the live writer")
    assert getattr(sc, "_tick_logger", None) is None, (
        "the failed wiring was cached, so no later tick can repair the tick log")

    # A tick must not raise merely because its log has no writer...
    sc.tick_log("loop-witness", "executed", step="no-writer")
    assert not _written(log_file), (
        "something wrote the file even though the writer never started")

    # ...and the next call must be able to heal it.
    monkeypatch.setattr(logging.handlers.QueueListener, "start", real_start)
    sc._get_tick_logger()
    assert isinstance(getattr(sc, "_tick_listener", None),
                      logging.handlers.QueueListener), (
        "the tick log stayed dead after the transient failure cleared")
    sc.tick_log("loop-witness", "executed", step="healed")
    _drain_and_close()
    assert "step=healed" in _written(log_file), (
        f"the repaired pipeline dropped the record: {_written(log_file)!r}")
