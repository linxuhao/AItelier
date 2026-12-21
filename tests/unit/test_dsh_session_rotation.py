"""A driver's root conversation as a chain of session segments (core/dsh_driver.py
SESSION_ROTATE_BYTES): the host moves a dormant driver past its limit to a new session,
a start does so only past SESSION_START_ROTATE_BYTES, the old log stays on disk, and
history reads every segment."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from core.drivers import DriverRegistry
from core.dsh_driver import DshDrivers
from core.dsh_host import supervise
from core.state_database import StateDatabase
from core.state_service import StateService
from tests.support import state_template

LIMIT = 64          # SESSION_ROTATE_BYTES: the dormant limit
START_LIMIT = 128   # SESSION_START_ROTATE_BYTES


def _log(runtime, row, size, session=None):
    """A session log of `size` bytes where DSH keeps it (one workspace directory)."""
    path = (runtime.root / row["driver_id"] / "home" / "sessions" / "--workspace--"
            / (session or row["session_id"]) / "session.v4.jsonl.zstd")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    return path


def _environ(proc):
    raw = open(f"/proc/{proc.pid}/environ", "rb").read().split(b"\0")
    return dict(item.decode().split("=", 1) for item in raw if b"=" in item)


@pytest.fixture
def runtime(tmp_path, state_db_copy, monkeypatch):
    monkeypatch.setattr("core.dsh_driver.SESSION_ROTATE_BYTES", LIMIT)
    monkeypatch.setattr("core.dsh_driver.SESSION_START_ROTATE_BYTES", START_LIMIT)
    db = StateDatabase(state_db_copy(state_template.state_registry_dsh, tmp_path / "state.sqlite"))
    StateService(db, actor="fixture", project_read_trusted=True).store.create_project("alpha", "Alpha")
    registry = DriverRegistry(db, "dsh-fixture-pepper-" * 3)
    registry.seed("fixture-owner-token")
    return DshDrivers(db, registry, tmp_path / "drivers", command=[sys.executable,
        "-c", "import time; time.sleep(90)"])


async def test_a_start_past_its_limit_continues_in_a_new_session_and_keeps_the_old_log(runtime):
    try:
        first = await runtime.start("alpha", actor="fixture")
        base, driver = first["session_id"], first["driver_id"]
        assert json.loads(runtime.get("alpha")["previous_sessions"]) == []
        assert _environ(runtime.processes["alpha"])["AITELIER_DSH_PREVIOUS_SESSIONS"] == "[]"
        assert _environ(runtime.processes["alpha"])["AITELIER_DSH_ROTATE_BYTES"] == str(LIMIT), \
            "the director drains at the size the host rotates a dormant driver at"
        await runtime.stop("alpha")

        _log(runtime, first, START_LIMIT - 1)
        await runtime.start("alpha", actor="fixture")
        assert runtime.get("alpha")["session_id"] == base, \
            "a start resumes a log under its own limit, though past the dormant one"

        old = _log(runtime, first, START_LIMIT)
        await runtime.start("alpha", actor="fixture")
        assert runtime.get("alpha")["session_id"] == base, "a running driver is never moved"
        await runtime.stop("alpha")

        await runtime.start("alpha", actor="fixture")
        second = runtime.get("alpha")
        assert second["session_id"] == f"aitelier-{driver}-2"
        assert json.loads(second["previous_sessions"]) == [base]
        assert old.read_bytes() == b"\0" * START_LIMIT, "the retired log is kept as it was"
        env = _environ(runtime.processes["alpha"])
        assert env["AITELIER_DSH_SESSION"] == second["session_id"]
        assert json.loads(env["AITELIER_DSH_PREVIOUS_SESSIONS"]) == [base]
        assert runtime.public(second)["session_id"] == second["session_id"]
        await runtime.stop("alpha")

        _log(runtime, second, START_LIMIT * 2)
        await runtime.start("alpha", actor="fixture")
        third = runtime.get("alpha")
        assert third["session_id"] == f"aitelier-{driver}-3"
        assert json.loads(third["previous_sessions"]) == [base, second["session_id"]]
        assert third["driver_id"] == driver, "the identity, token and notebook stay"
    finally:
        await runtime.close()


async def test_history_pages_every_segment_and_names_the_one_before(runtime, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api import authz
    from api.dsh_driver_routers import router, manager
    from api.sse_manager import stream_manager
    from unittest.mock import AsyncMock
    try:
        first = await runtime.start("alpha", actor="fixture")
        await runtime.stop("alpha")
        _log(runtime, first, START_LIMIT)
        await runtime.start("alpha", actor="fixture")
        live = runtime.get("alpha")
        base = first["session_id"]
        seen = []

        def read(command, **kwargs):
            seen.append(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"session_id": command[-3], "entries": [], "has_more": False, "next_before_seq": None}))
        monkeypatch.setattr("subprocess.run", read)

        page = runtime.history("alpha")
        assert page == {"driver_id": live["driver_id"], "session_id": live["session_id"], "previous_session_id": base,
                        "entries": [], "has_more": False, "next_before_seq": None}, \
            "a segment with no log yet is an empty page that still leads to the one before"
        assert seen == []
        _log(runtime, live, 1)
        page = runtime.history("alpha")
        assert (page["session_id"], page["previous_session_id"]) == (live["session_id"], base)
        assert seen[-1][-3] == live["session_id"]
        page = runtime.history("alpha", session_id=base, before_seq=7)
        assert (page["session_id"], page["previous_session_id"]) == (base, None)
        assert seen[-1][-3:-1] == [base, "7"]
        with pytest.raises(ValueError, match="not a root session of this driver"):
            runtime.history("alpha", session_id="aitelier-dsh-someone-else")

        app = FastAPI(); app.include_router(router)
        app.dependency_overrides[manager] = lambda: runtime
        app.dependency_overrides[authz.require_reader] = lambda: None
        with TestClient(app) as client:
            result = client.get(f"/api/dsh-drivers/alpha/history?session_id={base}&before_seq=3")
            assert result.status_code == 200, result.text
            assert result.json()["session_id"] == base and seen[-1][-3:-1] == [base, "3"]
            assert client.get("/api/dsh-drivers/alpha/history?session_id=../x").status_code == 422
            assert client.get("/api/dsh-drivers/alpha/history?session_id=unknown").status_code == 422
            # A live record names the session it belongs to.
            app.dependency_overrides[authz.require_writer] = lambda: None
            monkeypatch.setattr(authz, "request_identity", lambda _: SimpleNamespace(driver_id=live["driver_id"]))
            push = AsyncMock(); monkeypatch.setattr(stream_manager, "push_log", push)
            entry = {"seq": 1, "type": "assistant/message", "text": "x", "timestamp": 1}
            result = client.post("/api/dsh-drivers/alpha/activity", json={"phase": "running", "subagents": [], "event": entry})
            assert result.status_code == 200, result.text
            assert json.loads(push.call_args.args[1])["session_id"] == live["session_id"]
    finally:
        await runtime.close()


@pytest.fixture
def host_runtimes(tmp_path, state_db_copy, monkeypatch):
    monkeypatch.setattr("core.dsh_driver.SESSION_ROTATE_BYTES", LIMIT)
    monkeypatch.setattr("core.dsh_driver.SESSION_START_ROTATE_BYTES", START_LIMIT)
    db = StateDatabase(state_db_copy(state_template.state_registry_dsh, tmp_path / "state.sqlite"))
    StateService(db, actor="fixture", project_read_trusted=True).store.create_project("alpha", "Alpha")
    registry = DriverRegistry(db, "host-fixture-pepper-" * 3)
    registry.seed("fixture-owner")
    root = tmp_path / "drivers"; root.mkdir()
    (root / "runtime.json").write_text('{"mode":"host"}')
    backend = DshDrivers(db, registry, root)
    host = DshDrivers(db, registry, root, host_controller=True,
                      command=[sys.executable, "-c", "import time; time.sleep(90)"])
    return backend, host


async def _until(check, seconds=20):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.02)


async def test_the_host_moves_a_dormant_driver_past_the_limit_to_a_new_session(host_runtimes, capsys):
    backend, host = host_runtimes
    row = await backend.start("alpha", actor="fixture")
    stopped = asyncio.Event()
    task = asyncio.create_task(supervise(host, stopped, interval=0.01))
    try:
        await _until(lambda: host.running("alpha"))
        proc = host.processes["alpha"]
        backend.update("alpha", phase="running")
        _log(host, row, LIMIT)
        await asyncio.sleep(0.5)
        assert host.processes.get("alpha") is proc and proc.returncode is None, "a busy driver is left alone"
        assert backend.get("alpha")["session_id"] == row["session_id"]

        backend.update("alpha", phase="dormant")
        await _until(lambda: backend.get("alpha")["session_id"] != row["session_id"])
        await _until(lambda: host.running("alpha") and host.processes["alpha"] is not proc)
        assert proc.returncode == -15, "stopped by the supervisor, not crashed"
        moved = backend.get("alpha")
        assert moved["enabled"] == 1
        assert json.loads(moved["previous_sessions"]) == [row["session_id"]], \
            "moved at the dormant limit, below the one a start would rotate at"
        assert not (moved["last_error"] or "").startswith("DSH: failed start "), moved
        assert json.loads(_environ(host.processes["alpha"])["AITELIER_DSH_PREVIOUS_SESSIONS"]) == [row["session_id"]]
        assert "outgrew its log limit while dormant" in capsys.readouterr().out
    finally:
        stopped.set(); await task
