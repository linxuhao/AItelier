"""Acceptance measurements for HTTP response compression (iss-24ae65c31d234c3a).

Every assertion below is on bytes/status/headers the app ACTUALLY returned. None
inspects middleware configuration; the middleware is the product, not the test.

The checkout has no ``web/dist`` (gitignored). The ``aitelier:latest`` image sets
``AITELIER_WEB_DIST=/srv/web_dist`` and ships the built SPA there, so the asset
and Range arms below discover the real bundle under that directory (they do not
guess a hashed filename). A real uvicorn subprocess gets the same env. Nothing
here downloads anything: the frozen argv already runs this file in a
``--network none`` container with loopback available.

c1: a gzip client gets ``content-encoding: gzip`` on both large JSON reads, and
gunzipping the WIRE bytes gives exactly the identity arm's body. The identity
digests are pinned to the bytes measured at the BASE commit c84e914f (same seed,
with the compression middleware absent), so "no gzip for an identity client"
is checked against the pre-change body rather than against itself. The seed is
40 deterministic rows; the live backend's bigger bodies compress the same way.

c2: a byte Range over the real bundle answers 206 with no ``content-encoding``
and exactly the requested 100 file bytes; the real global SSE route answers with
no ``content-encoding``. Starlette's GZipMiddleware owns both exemptions — this
file never re-implements them. The SSE response is NEVER fully read: that stream
is unbounded, so only its headers are inspected.

c3: a real ``python -m uvicorn api.main:app`` subprocess on 127.0.0.1 (NOT a
TestClient) serves the same seeded database. The gzip wire size of ``/api/repos``
is measured and asserted under 150000 B, and its gunzipped digest equals the
identity arm's. In the SAME uvicorn run the SPA bundle under ``/assets/`` is
also measured: in this image it IS compressed (833148 B -> 261876 B gzip).
Reason measured, not assumed: Starlette's FileResponse only emits the
``http.response.pathsend`` ASGI event when the server advertises that key in
``scope["extensions"]``; uvicorn 0.54.0's h11 implementation does not advertise
it (no ``pathsend`` occurrence anywhere in the installed uvicorn), so the file
is streamed as ``http.response.body`` chunks that GZipMiddleware can rewrite.
If a different server did advertise pathsend the bundle would stay identity —
the assertion below pins what this tree actually serves, not that possibility.
"""
from __future__ import annotations

import gzip
import hashlib
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import api.dependencies as deps
from api.main import app  # noqa: F401 — imported the same way as the repo's other API tests

WEB_DIST = Path(os.environ.get("AITELIER_WEB_DIST", "/srv/web_dist"))
REPO_ROOT = Path(deps.__file__).resolve().parents[1]

# A seed small enough to run in a unit test, large enough to cross Starlette's
# 500-byte compression floor. All time-bearing columns are pinned so the
# identity body has one digest on every run.
N_PROJECTS = 40
REPO_PATH = "/srv/probe/repo"
CONFIG_NAME = "probe_config"
FIXED_UPDATED = "2026-01-01 00:00:00"
FIXED_CREATED = "2026-01-01T00:00:00"

# Measured on c84e914f (before api/main.py gained the middleware), with exactly
# the seed below and no compression in the stack. Lengths: 15446 / 21481 bytes.
PRE_CHANGE_SHA256 = {
    "/api/repos": "6dfb079064d0c6c058d0348831ebb7d15a59bf78f0044597fa6e1b946856ecb3",
    "/api/projects": "c7aae5268abfa9b77cf3ad2a8ea4335d548ebe1a7111121e7f9d90807c672719",
}


class _Engine:
    """The calls the two read builders make through ``get_skillflow``.

    A real engine would add no body bytes here, but it would also make the
    measurement depend on a live trace DB; a fixed stand-in keeps the identity
    digest reproducible. This is a stand-in for the ENGINE, never for the HTTP
    stack — every request below still goes through the real app.
    """

    def get_run_by_project(self, project_id):
        return {"id": f"run-{project_id}", "project_id": project_id,
                "status": "running", "current_node": "t_impl"}

    def list_runs(self, project_id=None, **_kwargs):
        return []

    def get_steps(self, run_id):
        return [{"step_id": "1", "status": "completed"}]

    def describe_config(self, name):
        return {"base": name, "addons": []}


@pytest.fixture(autouse=True)
def _cold_enrichment_memo():
    """The enrichment memo is process-global; a warm entry is not a measurement."""
    deps.clear_enrichment_memo()
    yield
    deps.clear_enrichment_memo()


def _seed(db) -> None:
    for i in range(N_PROJECTS):
        pid = f"gzip-probe-{i:03d}"
        db.ensure_project(
            pid,
            name=f"Probe project number {i:03d} with a fairly long name",
            repo_type="existing", repo_path=REPO_PATH, repo_url=None,
            config_name=CONFIG_NAME,
        )
    with db.get_connection() as conn:
        conn.execute("UPDATE runs SET updated_at = ?, created_at = ?",
                     (FIXED_UPDATED, FIXED_CREATED))
        conn.commit()


def _bundle() -> Path:
    assets = sorted((WEB_DIST / "assets").glob("*.js"))
    assert assets, f"no built JS bundle under {WEB_DIST / 'assets'}"
    return assets[0]


def test_c1_json_gzip_matches_identity_and_pre_change_body(
        client: TestClient, db_manager, monkeypatch):
    """Both large JSON reads: gzip on the wire, identical body either way."""
    _seed(db_manager)
    monkeypatch.setattr(deps, "get_skillflow", lambda: _Engine())
    monkeypatch.setattr(deps, "get_config_registry", lambda: None)

    for path, pre_change_sha in PRE_CHANGE_SHA256.items():
        identity = client.get(path, headers={"Accept-Encoding": "identity"})
        assert identity.status_code == 200
        assert identity.headers["content-type"] == "application/json"
        assert "content-encoding" not in identity.headers
        identity_sha = hashlib.sha256(identity.content).hexdigest()
        assert identity_sha == pre_change_sha, (
            f"{path} identity body changed from the pre-change bytes: "
            f"got {identity_sha}, expected {pre_change_sha}")

        with client.stream("GET", path, headers={"Accept-Encoding": "gzip"}) as gz:
            assert gz.status_code == 200
            assert gz.headers.get("content-encoding") == "gzip"
            wire = b"".join(gz.iter_raw())  # raw wire bytes: httpx's .content is already decompressed
        assert wire[:2] == b"\x1f\x8b"  # actual gzip framing, not a header claim
        gunzipped_sha = hashlib.sha256(gzip.decompress(wire)).hexdigest()
        assert gunzipped_sha == identity_sha, (
            f"{path}: gunzip(gzip wire) {gunzipped_sha} != identity {identity_sha}")

        print(f"c1 {path}: identity {len(identity.content)} B sha256={identity_sha}; "
              f"gzip wire {len(wire)} B")


def test_c2_range_206_and_event_stream_stay_identity(client: TestClient):
    """The Range and SSE exemptions are measured on real route responses."""
    bundle = _bundle()
    original = bundle.read_bytes()

    ranged = client.get(
        f"/assets/{bundle.name}",
        headers={"Range": "bytes=0-99", "Accept-Encoding": "gzip"},
    )
    assert ranged.status_code == 206
    assert "content-encoding" not in ranged.headers
    assert ranged.headers["content-range"] == f"bytes 0-99/{len(original)}"
    assert ranged.content == original[:100]

    # Real SSE route (api/main.py:1034). Read headers ONLY: the stream is endless.
    with client.stream("GET", "/api/events/stream",
                       headers={"Accept-Encoding": "gzip"}) as sse:
        assert sse.status_code == 200
        assert sse.headers["content-type"] == "text/event-stream; charset=utf-8"
        assert "content-encoding" not in sse.headers


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready(proc: subprocess.Popen, port: int, log_path: Path) -> None:
    deadline = time.monotonic() + 90.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"uvicorn exited {proc.returncode}: "
                                 f"{log_path.read_text(errors='replace')[-4000:]}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"uvicorn never listened on 127.0.0.1:{port}: "
                         f"{log_path.read_text(errors='replace')[-4000:]}")


def test_c3_real_uvicorn_wire_bytes_and_spa_bundle(tmp_path: Path):
    """Real uvicorn subprocess, loopback, real DB: measure both wire bodies."""
    from core.db_manager import DBManager

    home = tmp_path / "uvicorn-home"
    home.mkdir()
    _seed(DBManager(str(home / "aitelier.db")))

    port = _free_port()
    env = os.environ.copy()
    env.update({
        "AITELIER_HOME": str(home),
        "AITELIER_WEB_DIST": str(WEB_DIST),
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "PYTHONUNBUFFERED": "1",
    })
    log_path = tmp_path / "uvicorn.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.main:app",
             "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
            cwd=str(REPO_ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            _wait_ready(proc, port, log_path)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}",
                              timeout=60.0) as http:
                with http.stream("GET", "/api/repos",
                                 headers={"Accept-Encoding": "gzip"}) as gz:
                    assert gz.status_code == 200
                    assert gz.headers.get("content-encoding") == "gzip"
                    gzip_wire = b"".join(gz.iter_raw())
                gzip_bytes = len(gzip_wire)
                plain = gzip.decompress(gzip_wire)

                with http.stream("GET", "/api/repos",
                                 headers={"Accept-Encoding": "identity"}) as ident:
                    assert ident.status_code == 200
                    assert "content-encoding" not in ident.headers
                    identity_wire = b"".join(ident.iter_raw())

                plain_sha = hashlib.sha256(plain).hexdigest()
                assert plain_sha == hashlib.sha256(identity_wire).hexdigest(), (
                    "gunzipped gzip arm differs from the identity arm over real HTTP")
                assert gzip_bytes < 150_000, (
                    f"/api/repos gzip transfer was {gzip_bytes} B, not < 150000 B")

                bundle = _bundle()
                with http.stream("GET", f"/assets/{bundle.name}",
                                 headers={"Accept-Encoding": "gzip"}) as asset:
                    assert asset.status_code == 200
                    asset_ce = asset.headers.get("content-encoding")
                    asset_headers = dict(asset.headers)
                    asset_wire = b"".join(asset.iter_raw())
                # What this run measured (see module docstring for the reason):
                # uvicorn 0.54.0 streams FileResponse body chunks, so the
                # middleware CAN and DOES gzip the SPA bundle here.
                assert asset_ce == "gzip", (
                    f"{bundle.name}: measured content-encoding={asset_ce!r}, "
                    f"headers={asset_headers}")
                assert gzip.decompress(asset_wire) == bundle.read_bytes()

                print(f"c3 uvicorn /api/repos: gzip wire {gzip_bytes} B "
                      f"(identity {len(identity_wire)} B), sha256={plain_sha}; "
                      f"/assets/{bundle.name}: {bundle.stat().st_size} B -> "
                      f"{len(asset_wire)} B gzip")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
