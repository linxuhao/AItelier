"""A failing DSH completion model call must not render its traceback on the loop.

`POST /api/dsh-drivers/{project_id}/completion` streams from an async generator
`stream()` running on the event loop. When the worker-thread model call raised,
`stream()` used to call:

    logging.getLogger(__name__).error(
        "dsh driver: the model call failed for project %s session %s (%s)",
        project_id, body.session_id, gateway.active_model, exc_info=exc)

synchronously on the event-loop thread. The production root handler is a
`RichHandler(rich_tracebacks=True)` whose synchronous traceback table rendering
blocked the loop for 2.036 s (leaf uvicorn -> starlette stream_response ->
api/dsh_driver_routers.py -> logging.error -> rich/logging.py ->
rich/console.py -> rich/table.py).

The handler below reproduces that synchronous rendering cost deterministically:
it formats the full chained traceback and holds its emitting thread for
`HANDLER_S` while a heartbeat coroutine ticks on the event loop.

  * Pre-fix (base 4ee2fd694): `stream()` calls the handler inline on the event
    loop thread, so 0 heartbeats land between `emit` start and end and
    `emit_thread == loop_thread`.
  * Fixed: the handler runs on the module's FIFO daemon writer thread while the
    event loop keeps ticking, and the ERROR record (logger name, message args,
    `exc_info` traceback) plus the streamed error JSON chunk are preserved.
"""

import asyncio
import logging
import threading
import time
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api import authz, dsh_driver_routers
from core import ai_router
from core.drivers import Identity
from core.state_driver_notes import _redact

# Deterministic stand-in for Rich traceback rendering cost.
HANDLER_S = 0.5
# One heartbeat every 10 ms -> ~50 opportunities inside HANDLER_S.
BEAT_S = 0.01
# A blocked loop records 0; requiring 5 proves responsiveness under load noise.
MIN_BEATS_INSIDE = 5
# Bounded wait for asynchronous writer hand-off.
WAIT_S = 10.0


class _BlockingTracebackHandler(logging.Handler):
    """A synchronous handler whose emit mirrors Rich traceback rendering cost."""

    def __init__(self) -> None:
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


class _MinimalCompletionRuntime:
    """Minimal runtime stub for the real `/api/dsh-drivers/{pid}/completion` route."""

    def __init__(self, driver_id: str, session_id: str) -> None:
        self.driver_id = driver_id
        self.session_id = session_id
        self.gateways: dict = {}

    def get(self, project_id: str) -> dict:
        return {
            "project_id": project_id,
            "driver_id": self.driver_id,
            "enabled": 1,
            "model": "driver",
            "session_id": self.session_id,
        }

    def running(self, project_id: str) -> bool:
        return True


def _long_chained_exception() -> BaseException:
    """A deep exception chain matching what makes Rich traceback rendering slow."""
    exc: BaseException = RuntimeError("root cause: upstream gateway timed out")
    for i in range(48):
        try:
            raise ValueError(f"provider hop {i}: upstream returned HTTP 503") from exc
        except ValueError as e:
            exc = e
    return exc


async def test_completion_model_failure_is_logged_off_the_event_loop(
        monkeypatch, caplog):
    pid = f"dsh-fail-log-{uuid.uuid4().hex[:8]}"
    driver_id = f"dsh-{uuid.uuid4().hex[:8]}"
    session_id = f"aitelier-{driver_id}"
    active_model = "opencode/fixture-failing-model"
    boom = _long_chained_exception()

    class _FailingGateway:
        def __init__(self, model, **kwargs) -> None:
            self.active_model = active_model
            self.max_output_tokens = kwargs.get("max_output_tokens")
            self.thinking_effort = kwargs.get("thinking_effort")
            self.enable_thinking = kwargs.get("enable_thinking", True)

        def return_to_earlier(self, *, cold: bool = False) -> None:
            pass

        def generate_native(self, messages, tools=None):
            raise boom

    monkeypatch.setattr(ai_router, "AIGateway", _FailingGateway)
    runtime = _MinimalCompletionRuntime(driver_id=driver_id, session_id=session_id)
    app = FastAPI()
    app.include_router(dsh_driver_routers.router)
    app.dependency_overrides[dsh_driver_routers.manager] = lambda: runtime
    app.dependency_overrides[authz.require_writer] = lambda: None
    monkeypatch.setattr(
        authz, "request_identity",
        lambda _request: Identity("driver", driver_id, driver_id=driver_id))

    route_logger = logging.getLogger("api.dsh_driver_routers")
    handler = _BlockingTracebackHandler()
    route_logger.addHandler(handler)
    monkeypatch.setattr(route_logger, "level", logging.ERROR)
    monkeypatch.setattr(route_logger, "disabled", False)

    loop_thread = threading.get_ident()
    beats: list[float] = []
    stop_beating = asyncio.Event()

    async def heartbeat() -> None:
        while not stop_beating.is_set():
            beats.append(time.monotonic())
            await asyncio.sleep(BEAT_S)

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        with caplog.at_level(logging.ERROR, logger="api.dsh_driver_routers"):
            # Ensure the heartbeat coroutine is running before the request starts.
            deadline = time.monotonic() + WAIT_S
            while len(beats) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(BEAT_S)
            assert len(beats) >= 2, "heartbeat never started"

            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    f"/api/dsh-drivers/{pid}/completion",
                    json={
                        "session_id": session_id,
                        "messages": [{"role": "user", "content": "work"}],
                    },
                )

            # Wait for the off-loop writer to finish emitting while the loop
            # keeps beating. On base 4ee2fd694 the emit already blocked the loop
            # inside `client.post(...)`.
            deadline = time.monotonic() + WAIT_S
            while not handler.finished.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            drain = getattr(dsh_driver_routers, "_drain_completion_error_log", None)
            if drain is not None:
                assert await asyncio.to_thread(drain, WAIT_S)
    finally:
        stop_beating.set()
        if not heartbeat_task.done():
            heartbeat_task.cancel()
        try:
            await heartbeat_task
        except (asyncio.CancelledError, Exception):
            pass
        route_logger.removeHandler(handler)

    # ── preserved HTTP stream response ──────────────────────────────────
    assert response.status_code == 200, response.text
    assert response.text.startswith(" "), (
        f"expected keepalive whitespace prefix, got {response.text!r}")
    expected_error = _redact(f"{active_model}: {type(boom).__name__}: {boom}")[:2000]
    assert response.json() == {"error": expected_error}

    # ── preserved ERROR log record & traceback (handler + caplog) ───────
    assert handler.finished.is_set(), "the logging handler never finished"
    matching = [r for r in handler.records
                if r.name == "api.dsh_driver_routers" and pid in r.getMessage()]
    assert len(matching) == 1, (
        f"expected 1 ERROR record for {pid} on api.dsh_driver_routers, "
        f"got {handler.records}")
    record = matching[0]
    assert record.levelno == logging.ERROR
    assert record.msg == (
        "dsh driver: the model call failed for project %s session %s (%s)")
    assert record.args == (pid, session_id, active_model)
    assert record.getMessage() == (
        f"dsh driver: the model call failed for project {pid} "
        f"session {session_id} ({active_model})")
    assert record.exc_info is not None, "the record lost its traceback"
    assert record.exc_info[0] is type(boom)
    assert record.exc_info[1] is boom
    assert record.exc_info[2] is boom.__traceback__
    assert handler.formatted
    assert "Traceback (most recent call last)" in handler.formatted[0]
    assert "root cause: upstream gateway timed out" in handler.formatted[0]
    assert "provider hop 47: upstream returned HTTP 503" in handler.formatted[0]

    caplog_matching = [r for r in caplog.records
                       if r.name == "api.dsh_driver_routers"
                       and r.levelno == logging.ERROR
                       and pid in r.getMessage()]
    assert len(caplog_matching) == 1, (
        f"caplog did not observe the ERROR record for {pid}: {caplog.records}")
    assert caplog_matching[0].exc_info is not None
    assert caplog_matching[0].exc_info[1] is boom

    # ── regression witness: emit ran off-loop and loop stayed responsive ─
    assert handler.emit_thread is not None
    assert handler.emit_thread != loop_thread, (
        "the expensive logging handler ran on the event-loop thread")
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


def test_completion_failure_writer_is_fifo_daemon_and_survives_handler_errors(
        monkeypatch):
    """The FIFO writer keeps order and stays alive when a handler raises."""
    route_logger = logging.getLogger("api.dsh_driver_routers")
    seen: list[tuple[str, BaseException | None]] = []

    class _OneShotRaisingHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.ERROR)
            self.calls = 0
            self.done = threading.Event()

        def emit(self, record: logging.LogRecord) -> None:
            self.calls += 1
            exc = record.exc_info[1] if record.exc_info else None
            seen.append((record.args[1], exc))
            if self.calls == 1:
                raise RuntimeError("handler failed on the first record")
            self.done.set()

    handler = _OneShotRaisingHandler()
    route_logger.addHandler(handler)
    monkeypatch.setattr(route_logger, "level", logging.ERROR)
    monkeypatch.setattr(route_logger, "disabled", False)
    first = RuntimeError("first failure")
    second = RuntimeError("second failure")
    try:
        dsh_driver_routers._log_completion_failure(
            "fixture-project", "session-1", "fixture/model", first)
        dsh_driver_routers._log_completion_failure(
            "fixture-project", "session-2", "fixture/model", second)
        assert dsh_driver_routers._drain_completion_error_log(WAIT_S)
        assert handler.done.wait(WAIT_S)
    finally:
        route_logger.removeHandler(handler)

    assert [session for session, _ in seen] == ["session-1", "session-2"]
    assert [exc for _, exc in seen] == [first, second]
    writer = dsh_driver_routers._completion_error_thread
    assert writer is not None
    assert writer.name == "aitelier-dsh-completion-error-log"
    assert writer.daemon is True
    assert writer.is_alive()
