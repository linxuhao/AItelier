"""Focused witnesses for the V0 resident Godot dev-preview facility.

All tests are hermetic: fake GODOT_BIN / fake Xvfb executables, temp authorized
roots and state root, temp formal owners ledger + deployment fence (never the
real ~/.AItelier godot-control paths), no network, no GPU, no real formal locks.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SID_RE = re.compile(r"^dp_[0-9a-f]{16}$")
UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

FAKE_GODOT = r'''#!/usr/bin/env python3
import hashlib, json, os, struct, sys, time, zlib
from pathlib import Path

REC_KEYS = ("HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR",
            "DISPLAY", "GODOT_RENDER_BACKEND", "AITELIER_DEV_PREVIEW_GENERATION",
            "AITELIER_DEV_PREVIEW_CONTROL_DIR", "AITELIER_DEV_PREVIEW_RES")

def record(kind, extra=None):
    path = os.environ.get("FAKE_GODOT_RECORD")
    if not path:
        return
    entry = {"kind": kind, "argv": sys.argv[1:],
             "env": {k: os.environ.get(k) for k in REC_KEYS}}
    if extra:
        entry.update(extra)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")

def project_from_argv(argv):
    if "--path" in argv:
        return Path(argv[argv.index("--path") + 1])
    return None

def find_syntax_errors(proj):
    errors = []
    for p in sorted(proj.rglob("*.gd")):
        if ".godot" in p.parts or p.name == "_aitelier_preview_probe.gd":
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if "BROKEN_SYNTAX" in line:
                errors.append((p.relative_to(proj).as_posix(), i))
    return errors

def write_png(path, width, height, seed):
    h = hashlib.sha256(seed.encode()).digest()
    r, g, b = h[0], h[1], h[2]
    raw = (b"\x00" + bytes([r, g, b]) * width) * height
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 6))
    png += chunk(b"IEND", b"")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(png)

def label(proj):
    try:
        return (proj / "label.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return "unlabeled"

def resident(proj, argv):
    version = os.environ.get("FAKE_GODOT_VERSION", "4.7.2.stable")
    gen = int(os.environ.get("AITELIER_DEV_PREVIEW_GENERATION", "0"))
    cdir = Path(os.environ.get("AITELIER_DEV_PREVIEW_CONTROL_DIR", ""))
    cdir.mkdir(parents=True, exist_ok=True)
    home = Path(os.environ["HOME"])
    userdir = home / ".local" / "share" / "godot" / "app_userdata" / "preview"
    userdir.mkdir(parents=True, exist_ok=True)
    (userdir / "save.json").write_text(json.dumps({"label": label(proj), "generation": gen}))
    sys.stdout.write("Godot Engine v%s (fake preview runtime)\n" % version)
    sys.stdout.write("DISPLAY=%s\nHOME=%s\nLABEL=%s\nPREVIEW_GENERATION=%d\n" % (
        os.environ.get("DISPLAY", ""), os.environ.get("HOME"), label(proj), gen))
    sys.stdout.flush()
    sys.stderr.write("Using Device: llvmpipe\n")
    sys.stderr.flush()
    record("resident", {"label": label(proj), "generation": gen})
    (cdir / "ready.json").write_text(json.dumps(
        {"pid": os.getpid(), "generation": gen, "version": version}))
    frames = 0
    seq = 0
    def reply(rid, payload):
        p = cdir / (rid + ".reply.json")
        tmp = cdir / (rid + ".reply.json.tmp")
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, p)
    while True:
        frames += 1
        reqs = sorted(cdir.glob("*.request.json"))
        if reqs:
            rp = reqs[0]
            try:
                req = json.loads(rp.read_text())
            except Exception:
                time.sleep(0.02)
                continue
            rid = str(req.get("id", ""))
            actions = req.get("actions") or []
            inputs = []
            captures = []
            if int(req.get("generation", -1)) != gen:
                reply(rid, {"ok": False, "reply_id": rid,
                            "error": "generation mismatch", "generation": gen})
                try:
                    rp.unlink()
                except OSError:
                    pass
                continue
            record("request", {"reply_id": rid, "actions": [a.get("type") for a in actions]})
            for a in actions:
                kind = a.get("type")
                if kind in ("mouse_move", "mouse_click", "key", "touch"):
                    inputs.append({k: a.get(k) for k in ("type", "x", "y", "button", "key", "phase") if k in a})
                elif kind == "wait_frames":
                    total = max(1, int(a.get("frames", 1))) * float(
                        os.environ.get("FAKE_WAIT_FRAMES_SEC", "0.01"))
                    end = time.monotonic() + min(total, 9.0)
                    while time.monotonic() < end:
                        time.sleep(0.01)
                elif kind == "look":
                    cp = a.get("capture_path")
                    if cp:
                        seed = "%s|%d|%d|%d" % (label(proj), gen, seq, frames)
                        try:
                            w, h = (int(x) for x in os.environ.get(
                                "AITELIER_DEV_PREVIEW_RES", "1280x720").lower().split("x"))
                        except Exception:
                            w, h = 64, 36
                        write_png(cp, w, h, seed)
                        captures.append({"path": cp, "width": w, "height": h})
                        seq += 1
            state = {"label": label(proj), "generation": gen, "frames": frames,
                     "inputs": inputs}
            blob = proj / "state_blob.txt"
            if blob.is_file():
                state["blob"] = blob.read_text(encoding="utf-8", errors="replace")
            reply(rid, {"ok": True, "reply_id": rid, "generation": gen,
                        "frames": frames, "inputs": inputs, "captures": captures,
                        "state": state})
            try:
                rp.unlink()
            except OSError:
                pass
        time.sleep(0.02)

def main():
    argv = sys.argv[1:]
    if "--version" in argv:
        print(os.environ.get("FAKE_GODOT_VERSION", "4.7.2.stable"))
        return 0
    proj = project_from_argv(argv)
    if "--import" in argv:
        record("import", {"project": str(proj)})
        if proj is None or not (proj / "project.godot").is_file():
            sys.stderr.write("ERROR: project.godot not found\n")
            return 1
        errs = find_syntax_errors(proj)
        if errs:
            for rel, line in errs:
                sys.stderr.write('SCRIPT ERROR: Parse Error: Unexpected token "BROKEN_SYNTAX"\n')
                sys.stderr.write("          at: GDScript::reload (res://%s:%d)\n" % (rel, line))
            return 1
        gd = proj / ".godot"
        gd.mkdir(exist_ok=True)
        (gd / "imported").write_text("fake-import")
        return 0
    if "--export-release" in argv or "--export-debug" in argv:
        flag = "--export-release" if "--export-release" in argv else "--export-debug"
        idx = argv.index(flag)
        out = Path(argv[idx + 2])
        record("web_export", {"output": str(out), "project": str(proj)})
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("<!doctype html><title>fake preview export</title>")
        (out.parent / "index.wasm").write_bytes(b"fake-wasm")
        return 0
    if proj is not None:
        resident(proj, argv)
        return 0
    sys.stderr.write("fake godot: unsupported invocation\n")
    return 2

if __name__ == "__main__":
    sys.exit(main())
'''

FAKE_XVFB = r'''#!/usr/bin/env python3
import json, os, sys, time
rec = os.environ.get("FAKE_XVFB_RECORD")
if rec:
    with open(rec, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid()}) + "\n")
time.sleep(120)
'''

FORMAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS render_owners (
    owner_id TEXT PRIMARY KEY,
    resource TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    status TEXT NOT NULL,
    actor TEXT NOT NULL,
    started_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    ended_at REAL,
    reason TEXT,
    UNIQUE(resource, generation)
)
"""


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    cp = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=test@example.invalid",
         "-c", "user.name=Preview Test", *args],
        capture_output=True, text=True, env=env, timeout=30)
    assert cp.returncode == 0, f"git {args} failed: {cp.stderr}"
    return cp.stdout.strip()


def make_repo(root: Path, name: str = "game", files: dict | None = None,
              project_godot: str | None = None) -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    if project_godot is None:
        project_godot = ('config_version=5\n\n[application]\n'
                         'config/name="Preview Test"\nrun/main_scene="res://main.tscn"\n')
    (repo / "project.godot").write_text(project_godot, encoding="utf-8")
    (repo / "main.gd").write_text("extends Node\n\nfunc _ready() -> void:\n\tpass\n",
                                  encoding="utf-8")
    (repo / "label.txt").write_text("alpha", encoding="utf-8")
    for rel, content in (files or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def create_formal_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(FORMAL_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def formal_insert(path: Path, status: str, owner_id: str = "formal-owner-1",
                  generation: int = 1) -> None:
    conn = sqlite3.connect(path)
    try:
        now = time.time()
        conn.execute(
            "INSERT OR REPLACE INTO render_owners (owner_id,resource,project_id,"
            "run_id,operation_id,generation,status,actor,started_at,heartbeat_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (owner_id, "render", "project-a", "run-1", "op-1", generation,
             status, "formal-test", now, now))
        conn.commit()
    finally:
        conn.close()


def formal_rows(path: Path) -> list[dict]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM render_owners ORDER BY generation, owner_id")]
    finally:
        conn.close()


def formal_clear(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM render_owners")
        conn.commit()
    finally:
        conn.close()


def tree_snapshot(root: Path) -> dict:
    out = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st = os.lstat(p)
        if stat.S_ISREG(st.st_mode):
            out[rel] = (st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        elif stat.S_ISDIR(st.st_mode):
            out[rel + "/"] = "dir"
        else:
            out[rel] = "other"
    return out


def read_state(harness, sid: str) -> dict:
    return json.loads((harness["state"] / "sessions" / sid / "state.json").read_text())


def read_slots(harness) -> list[dict]:
    path = harness["state"] / "preview-slots.sqlite3"
    if not path.exists():
        return []
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM slots ORDER BY slot_id")]
    finally:
        conn.close()


def read_queue(harness) -> list[dict]:
    path = harness["state"] / "preview-slots.sqlite3"
    if not path.exists():
        return []
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM queue ORDER BY id")]
    finally:
        conn.close()


def write_slot(harness, **row) -> None:
    path = harness["state"] / "preview-slots.sqlite3"
    conn = sqlite3.connect(path, timeout=5)
    try:
        cols = ["slot_id", "status", "owner_id", "worker_id", "session_id", "pid",
                "boot_id", "process_start_ticks", "lease_expires_at", "heartbeat_at",
                "generation", "reason", "operation_id", "action", "started_at", "ended_at"]
        values = {c: row.get(c) for c in cols}
        conn.execute(
            "INSERT OR REPLACE INTO slots (%s) VALUES (%s)" % (
                ",".join(cols), ",".join(["?"] * len(cols))),
            [values[c] for c in cols])
        conn.commit()
    finally:
        conn.close()


def wait_until(pred, timeout: float = 5.0, interval: float = 0.03):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = pred()
            if last:
                return last
        except Exception as exc:  # sqlite busy while fenced
            last = exc
        time.sleep(interval)
    raise AssertionError(f"condition not reached in {timeout}s (last={last!r})")


def pid_alive(pid: int) -> bool:
    try:
        st = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    state = st[st.rindex(")") + 2:].split()[0]
    return state != "Z"


def proc_start_ticks(pid: int) -> str:
    st = Path(f"/proc/{pid}/stat").read_text()
    return st[st.rindex(")") + 2:].split()[19]


def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def record_lines(harness, name: str = "godot") -> list[dict]:
    p = harness["record"] if name == "godot" else harness["xvfb_record"]
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


@pytest.fixture
def harness(tmp_path):
    root = tmp_path
    authorized = root / "authorized"
    authorized.mkdir()
    state = root / "state"
    formal = root / "formal"
    formal.mkdir()
    owners_db = formal / "owners.sqlite3"
    create_formal_db(owners_db)
    lock = formal / "deployment-admission.lock"
    lock.write_bytes(b"")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    fake_godot = bin_dir / "fake-godot"
    fake_godot.write_text(FAKE_GODOT, encoding="utf-8")
    fake_godot.chmod(0o755)
    fake_xvfb = bin_dir / "fake-xvfb"
    fake_xvfb.write_text(FAKE_XVFB, encoding="utf-8")
    fake_xvfb.chmod(0o755)
    record = root / "godot.jsonl"
    xvfb_record = root / "xvfb.jsonl"
    user_home = root / "userhome"
    (user_home / ".local" / "share" / "godot" / "app_userdata" / "preview").mkdir(parents=True)
    sentinel = user_home / ".local" / "share" / "godot" / "app_userdata" / "preview" / "save.json"
    sentinel.write_text("USER-SENTINEL")
    aitelier_home = root / "aitelier-home"
    aitelier_home.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "PYTHONPATH": str(REPO_ROOT),
        "HOME": str(user_home),
        "AITELIER_HOME": str(aitelier_home),
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(state),
        "AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS": str(authorized),
        "AITELIER_DEV_PREVIEW_WORKER_ID": "worker-1",
        "AITELIER_DEV_PREVIEW_OWNER": "owner-a",
        "AITELIER_DEV_PREVIEW_ATTEMPT": "attempt-a",
        "AITELIER_DEV_PREVIEW_PROJECT": "project-a",
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(owners_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(lock),
        "GODOT_BIN": str(fake_godot),
        "AITELIER_DEV_PREVIEW_XVFB_BIN": str(fake_xvfb),
        "FAKE_GODOT_RECORD": str(record),
        "FAKE_XVFB_RECORD": str(xvfb_record),
        "AITELIER_PREVIEW_SLOTS": "1",
        "AITELIER_PREVIEW_LEASE_SEC": "5",
        "AITELIER_PREVIEW_HEARTBEAT_SEC": "0.2",
        "AITELIER_PREVIEW_QUEUE_MAX": "4",
        "AITELIER_PREVIEW_QUEUE_WAIT_SEC": "5",
        "AITELIER_DEV_PREVIEW_SLOT_POLL_SEC": "0.02",
        "AITELIER_DEV_PREVIEW_FORMAL_POLL_SEC": "0.05",
        "AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC": "10",
        "AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC": "10",
        "AITELIER_DEV_PREVIEW_START_WAIT_SEC": "5",
        "AITELIER_DEV_PREVIEW_DISPLAY_READY_SEC": "0.05",
        "AITELIER_DEV_PREVIEW_STOP_WAIT_SEC": "2",
        "AITELIER_DEV_PREVIEW_LOG_TAIL_BYTES": "4096",
        "FAKE_WAIT_FRAMES_SEC": "0.01",
    }
    h = {
        "root": root, "authorized": authorized, "state": state, "formal": formal,
        "owners_db": owners_db, "lock": lock, "env": env, "record": record,
        "xvfb_record": xvfb_record, "user_home": user_home, "sentinel": sentinel,
        "aitelier_home": aitelier_home, "fake_godot": fake_godot,
        "fake_xvfb": fake_xvfb, "sessions": [],
    }
    yield h
    # Best-effort cleanup: stop every session created in this temp state root.
    if state.is_dir():
        for child in sorted((state / "sessions").glob("dp_*")) if (state / "sessions").is_dir() else []:
            try:
                subprocess.run([sys.executable, "-m", "aitelier.dev_preview", "stop",
                                child.name], cwd=str(REPO_ROOT), env=env,
                               capture_output=True, timeout=8)
            except Exception:
                pass
    # Fallback: kill only pids recorded in this test's own state files whose
    # /proc start identity still matches.
    if (state / "sessions").is_dir():
        for sp in (state / "sessions").glob("dp_*/state.json"):
            try:
                rec = json.loads(sp.read_text())
                for p in (rec.get("runtime") or {}).get("processes") or []:
                    pid = p.get("pid")
                    ticks = p.get("process_start_ticks")
                    if isinstance(pid, int) and pid > 0 and ticks:
                        try:
                            if Path(f"/proc/{pid}/stat").exists() and \
                                    proc_start_ticks(pid) == ticks:
                                os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
            except Exception:
                pass


def cli(harness, *args: str, env_override: dict | None = None,
        timeout: float = 30.0) -> subprocess.CompletedProcess:
    env = dict(harness["env"])
    if env_override:
        env.update(env_override)
    return subprocess.run([sys.executable, "-m", "aitelier.dev_preview", *args],
                          cwd=str(REPO_ROOT), env=env, capture_output=True,
                          text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def parse_single(cp: subprocess.CompletedProcess) -> dict:
    text = cp.stdout
    assert text.strip(), f"empty stdout (stderr={cp.stderr[:300]!r})"
    assert text.strip().count("\n") == 0, f"stdout must be one JSON object: {text[:200]!r}"
    env = json.loads(text)
    assert isinstance(env, dict)
    assert env["schema"] == "dev-preview-session/v0"
    assert UTC_Z_RE.match(env["timestamp_utc"]), env["timestamp_utc"]
    assert len(text.encode("utf-8")) <= 16384, len(text.encode("utf-8"))
    assert env["limits"]["screenshot_base64"] is False
    return env


def start_session(harness, repo: Path, **env_override) -> tuple[str, dict]:
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo), env_override=env_override or None)
    env = parse_single(cp)
    assert cp.returncode == 0, (cp.returncode, env.get("refusal"), cp.stderr)
    assert env["ok"] is True and env["status"] == "ok"
    sid = env["identity"]["session_id"]
    assert SID_RE.match(sid)
    harness["sessions"].append(sid)
    return sid, env


def session_dir(harness, sid: str) -> Path:
    return harness["state"] / "sessions" / sid


def evidence_shots(harness, sid: str) -> list[Path]:
    d = session_dir(harness, sid) / "evidence"
    return sorted(d.glob("shot-*.png")) if d.is_dir() else []


# ── 1. CLI contract ─────────────────────────────────────────────────────────
def test_cli_contract_start_look_play_logs_health(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "alpha"})
    commit = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo))
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True and env["status"] == "ok"
    assert env["command"] == "start"
    ident = env["identity"]
    assert ident["worker_id"] == "worker-1" and ident["owner"] == "owner-a"
    assert ident["attempt_id"] == "attempt-a" and ident["project_id"] == "project-a"
    assert ident["operation_id"].startswith("preview-op-")
    sid = ident["session_id"]
    assert SID_RE.match(sid)
    harness["sessions"].append(sid)
    src = env["source"]
    assert src["commit"] == commit and src["tree"] == tree
    assert src["dirty"] is False and src["untracked_policy"] == "include-nonignored"
    assert re.match(r"^[0-9a-f]{64}$", src["sync_manifest_sha256"])
    assert src["path_count"] >= 3 and src["generation"] == 1
    assert env["runtime"]["state"] == "running" and env["runtime"]["verified"] is True
    assert env["runtime"]["render_backend"] == "cpu"
    sdir = session_dir(harness, sid)
    for sub in ("source", "home", "xdg/data", "xdg/config", "xdg/cache", "tmp",
                "logs", "evidence", "cache"):
        assert (sdir / sub).is_dir(), sub
        assert stat.S_IMODE((sdir / sub).stat().st_mode) & 0o077 == 0, sub
    assert (sdir / "state.json").is_file()
    assert stat.S_IMODE((sdir / "state.json").stat().st_mode) == 0o600
    # Source worktree untouched and no probe/.godot leaked into it.
    assert _git(repo, "status", "--porcelain") == ""
    assert not (repo / "_aitelier_preview_probe.gd").exists()
    assert not (repo / ".godot").exists()
    resident = [r for r in record_lines(harness) if r["kind"] == "resident"]
    assert resident, "fake runtime never started"
    renv = resident[-1]["env"]
    assert renv["HOME"] == str(sdir / "home")
    assert renv["XDG_DATA_HOME"] == str(sdir / "xdg" / "data")
    assert renv["XDG_CONFIG_HOME"] == str(sdir / "xdg" / "config")
    assert renv["XDG_CACHE_HOME"] == str(sdir / "xdg" / "cache")
    assert renv["TMPDIR"] == str(sdir / "tmp")
    assert renv["DISPLAY"] and renv["DISPLAY"].startswith(":")
    assert renv["AITELIER_DEV_PREVIEW_CONTROL_DIR"] == str(sdir / "tmp" / "control")
    assert renv["GODOT_RENDER_BACKEND"] == "cpu"
    # Xvfb display helper was launched for windowed CPU runtime.
    assert record_lines(harness, "xvfb"), "Xvfb helper not launched"

    # look: fresh screenshot path/hash/size/dims, no inline base64.
    cp = cli(harness, "look", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True and env["status"] == "ok"
    assert env["identity"]["session_id"] == sid
    assert env["source"]["generation"] == 1
    assert env["runtime"]["verified"] is True and isinstance(env["runtime"]["pid"], int)
    assert env["slot"]["slot_id"] == 1 and env["slot"]["slot_capacity"] == 1
    assert env["slot"]["backend"] == "cpu" and UTC_Z_RE.match(env["slot"]["lease_expires_utc"])
    shots = env["evidence"]["screenshots"]
    assert len(shots) == 1 and shots[0]["fresh"] is True
    shot = Path(shots[0]["path"])
    assert str(shot).startswith(str(sdir / "evidence"))
    assert shot.is_file() and not shot.is_symlink()
    data = shot.read_bytes()
    assert shots[0]["bytes"] == len(data)
    assert shots[0]["sha256"] == hashlib.sha256(data).hexdigest()
    assert shots[0]["width"] > 0 and shots[0]["height"] > 0
    assert shots[0]["generation"] == 1
    assert "data:image" not in cp.stdout
    assert env["evidence"]["state_snapshot"]["label"] == "alpha"

    # health
    cp = cli(harness, "health")
    health = parse_single(cp)
    assert cp.returncode == 0 and health["ok"] is True
    res = health["result"]
    assert res["worker"]["worker_id"] == "worker-1" and res["worker"]["alive"] is True
    assert res["slots"]["capacity"] == 1 and res["slots"]["used"] == 0
    assert res["slots"]["queue_count"] == 0
    assert res["formal_render_owner_active"] is False
    assert res["deployment_fence_held"] is False
    assert res["formal"]["formal_demand"] is False
    assert res["render_backend"]["mode"] == "cpu"
    assert [s["session_id"] for s in res["sessions"]] == [sid]

    # logs: bounded own tails from server-chosen log paths.
    cp = cli(harness, "logs", sid)
    logs = parse_single(cp)
    assert cp.returncode == 0 and logs["ok"] is True
    by_stream = {e["stream"]: e for e in logs["evidence"]["logs"]}
    assert set(by_stream) == {"stdout", "stderr"}
    assert "Godot Engine" in by_stream["stdout"]["tail"]
    assert "LABEL=alpha" in by_stream["stdout"]["tail"]
    assert "Using Device" in by_stream["stderr"]["tail"]
    for e in logs["evidence"]["logs"]:
        assert e["path"] == str(sdir / "logs" / f"{e['stream']}.log")
        assert e["bytes"] > 0

    # play: bounded declarative actions, state + fresh screenshot metadata.
    actions = [
        {"type": "mouse_move", "x": 10, "y": 20},
        {"type": "mouse_click", "x": 10, "y": 20, "button": "left"},
        {"type": "key", "key": "space"},
        {"type": "touch", "x": 5, "y": 6, "phase": "press"},
        {"type": "wait_frames", "frames": 2},
        {"type": "look"},
    ]
    cp = cli(harness, "play", sid, "--actions", json.dumps(actions))
    play = parse_single(cp)
    assert cp.returncode == 0 and play["ok"] is True and play["status"] == "ok"
    assert play["result"]["actions_applied"] == 6
    kinds = [i["type"] for i in play["result"]["inputs"]]
    assert kinds == ["mouse_move", "mouse_click", "key", "touch"]
    assert play["result"]["state"]["label"] == "alpha"
    assert play["evidence"]["state_snapshot"]["label"] == "alpha"
    assert len(play["evidence"]["screenshots"]) == 1
    assert play["evidence"]["screenshots"][0]["fresh"] is True
    assert play["slot"]["slot_id"] == 1
    assert play["evidence"]["logs"]
    # play without explicit look still returns fresh screenshot metadata.
    cp = cli(harness, "play", sid, "--actions", json.dumps([{"type": "wait_frames", "frames": 1}]))
    play2 = parse_single(cp)
    assert cp.returncode == 0 and play2["ok"] is True
    assert len(play2["evidence"]["screenshots"]) == 1

    # invalid action schema refuses with zero runtime/slot/evidence effect.
    ev_before = sorted(p.name for p in (sdir / "evidence").iterdir())
    rec_before = len(record_lines(harness))
    slots_before = read_slots(harness)
    for bad in (
        [{"type": "shell", "cmd": "touch /tmp/dev-preview-evil"}],
        [{"type": "script", "path": "/etc/passwd"}],
        [{"type": "look", "capture_path": "/tmp/dev-preview-evil.png"}],
        [{"type": "eval", "expr": "1+1"}],
        [{"type": "key", "key": "../../etc/passwd"}],
        [{"type": "mouse_move", "x": 999999, "y": 0}],
    ):
        cp = cli(harness, "play", sid, "--actions", json.dumps(bad))
        err = parse_single(cp)
        assert cp.returncode != 0 and err["ok"] is False and err["status"] == "refused"
        assert err["refusal"]["blocked_by"] == "invalid_action"
        assert err["evidence"]["screenshots"] == []
    assert sorted(p.name for p in (sdir / "evidence").iterdir()) == ev_before
    assert len(record_lines(harness)) == rec_before
    assert read_slots(harness) == slots_before
    assert not Path("/tmp/dev-preview-evil").exists()
    assert not Path("/tmp/dev-preview-evil.png").exists()

    # caller-supplied destination path argument is refused with zero effect.
    cp = cli(harness, "look", sid, "--out", "/tmp/dev-preview-out.png")
    err = parse_single(cp)
    assert cp.returncode == 2 and err["ok"] is False and err["status"] == "refused"
    assert err["refusal"]["blocked_by"] == "not_authorized"
    assert not Path("/tmp/dev-preview-out.png").exists()


# ── 2. identity / unknown / zero effect ─────────────────────────────────────
def test_unknown_and_wrong_identity_refusals_zero_effect(harness):
    repo = make_repo(harness["authorized"], "game")
    sid, _ = start_session(harness, repo)
    sdir = session_dir(harness, sid)
    cli(harness, "look", sid)
    before_state = tree_snapshot(harness["state"])
    before_slots = read_slots(harness)
    before_records = len(record_lines(harness))

    # Unknown session ids refuse without touching state.
    before_unknown = tree_snapshot(harness["root"])
    for cmd in (
        ("look", "dp_0000000000000000"),
        ("logs", "dp_0000000000000000"),
        ("stop", "dp_0000000000000000"),
        ("play", "dp_0000000000000000", "--actions", '[{"type":"wait_frames","frames":1}]'),
        ("health", "--session", "dp_0000000000000000"),
        ("look", "../../etc"),
    ):
        cp = cli(harness, *cmd)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False and env["status"] == "refused"
        assert env["refusal"]["blocked_by"] == "not_authorized"
    assert tree_snapshot(harness["root"]) == before_unknown
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo), "--dest", "/tmp/dev-preview-dest")
    err = parse_single(cp)
    assert cp.returncode == 2 and err["ok"] is False and err["status"] == "refused"
    assert err["refusal"]["blocked_by"] == "not_authorized"
    assert tree_snapshot(harness["root"]) == before_unknown
    assert not Path("/tmp/dev-preview-dest").exists()

    # Wrong owner / worker / attempt / project all refuse with zero effect.
    for override in (
        {"AITELIER_DEV_PREVIEW_OWNER": "other-owner"},
        {"AITELIER_DEV_PREVIEW_WORKER_ID": "other-worker"},
        {"AITELIER_DEV_PREVIEW_ATTEMPT": "other-attempt"},
        {"AITELIER_DEV_PREVIEW_PROJECT": "other-project"},
    ):
        for cmd in (("look", sid), ("logs", sid), ("stop", sid),
                    ("health", "--session", sid),
                    ("reload", sid)):
            cp = cli(harness, *cmd, env_override=override)
            env = parse_single(cp)
            assert cp.returncode != 0 and env["ok"] is False
            assert env["status"] == "refused"
            assert env["refusal"]["blocked_by"] == "not_authorized"
            assert env["identity"]["session_id"] is None
    assert tree_snapshot(harness["state"]) == before_state
    assert read_slots(harness) == before_slots
    assert len(record_lines(harness)) == before_records

    # start with mismatched caller project/attempt refuses before creating anything.
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "wrong",
             "--worktree", str(repo))
    err = parse_single(cp)
    assert cp.returncode != 0 and err["refusal"]["blocked_by"] == "not_authorized"
    assert tree_snapshot(harness["state"]) == before_state


# ── 3. isolation/sync source boundary ───────────────────────────────────────
def test_source_boundary_refusals_zero_effect(harness):
    # Explicit GPU request with no render node fails with a reason; never a
    # silent CPU pass and never creates session state.
    gpu_repo = make_repo(harness["authorized"], "gpu-game", {})
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(gpu_repo),
             env_override={"AITELIER_DEV_PREVIEW_RENDER_BACKEND": "gpu"})
    gpu_err = parse_single(cp)
    assert cp.returncode != 0 and gpu_err["ok"] is False and gpu_err["status"] == "failed"
    assert gpu_err["refusal"]["code"] == "render_backend_unavailable"
    assert not (harness["state"] / "sessions").exists()
    assert record_lines(harness) == []
    outside = make_repo(harness["root"], "outside", {})
    # outside authorized root
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(outside))
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False and env["status"] == "refused"
    assert env["refusal"]["blocked_by"] == "source_boundary"
    assert not (harness["state"] / "sessions").exists()
    assert record_lines(harness) == []
    # non-git dir inside authorized root
    plain = harness["authorized"] / "plain"
    plain.mkdir()
    (plain / "project.godot").write_text("config_version=5\n")
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(plain))
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "source_boundary"
    # traversal / relative path refused
    for raw in (str(harness["authorized"]) + "/../outside", "authorized/game",
                "/etc/passwd"):
        cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
                 "--worktree", raw)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["blocked_by"] in ("source_boundary", "symlink_refused")
    # symlink worktree argument and symlink ancestor
    link_repo = harness["authorized"] / "link-repo"
    link_repo.symlink_to(outside)
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(link_repo))
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "symlink_refused"
    link_dir = harness["authorized"] / "linkdir"
    link_dir.symlink_to(outside.parent)
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(link_dir / "outside"))
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "symlink_refused"
    assert not (harness["state"] / "sessions").exists()
    assert record_lines(harness) == []

    # per-file refusals: symlink, FIFO, secret, nested project.
    repo = make_repo(harness["authorized"], "game", {"label.txt": "alpha"})
    cases = []
    sym = repo / "evil-link"
    sym.symlink_to("/etc/passwd")
    cases.append(("symlink_refused", sym, None))
    fifo = repo / "data.fifo"
    os.mkfifo(fifo)
    cases.append(("symlink_refused", fifo, None))
    secret = repo / "config.pem"
    secret.write_text("TOPSECRETVALUE")
    cases.append(("secret_path_refused", secret, None))
    for code, path, _ in cases:
        cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
                 "--worktree", str(repo))
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False and env["status"] == "refused"
        assert env["refusal"]["blocked_by"] == code, (path, env["refusal"])
        assert "TOPSECRETVALUE" not in cp.stdout and "TOPSECRETVALUE" not in cp.stderr
        assert not (harness["state"] / "sessions").exists()
        assert record_lines(harness) == []
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    nested = repo / "sub" / "project.godot"
    nested.parent.mkdir()
    nested.write_text("config_version=5\n")
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo))
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "other_project_refused"
    assert not (harness["state"] / "sessions").exists()
    assert record_lines(harness) == []
    shutil.rmtree(repo / "sub")

    # --untracked refuse refuses dirty/untracked, zero effect.
    (repo / "untracked.txt").write_text("u")
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo), "--untracked", "refuse")
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "source_boundary"
    assert not (harness["state"] / "sessions").exists()
    (repo / "untracked.txt").unlink()
    (repo / "label.txt").write_text("dirty")
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo), "--untracked", "refuse")
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "source_boundary"
    assert not (harness["state"] / "sessions").exists()
    # clean repo with ignored file is allowed under refuse; default adds tracked
    # modifications/deletions and non-ignored untracked with dirty=true.
    _git(repo, "checkout", "--", "label.txt")
    (repo / ".gitignore").write_text("ignored.log\n")
    (repo / "ignored.log").write_text("ignored")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    (repo / "label.txt").write_text("v2")
    (repo / "main.gd").unlink()
    (repo / "new_untracked.gd").write_text("extends Node\n")
    sid, start_env = start_session(harness, repo)
    src = start_env["source"]
    assert src["dirty"] is True and src["untracked_policy"] == "include-nonignored"
    sd = session_dir(harness, sid)
    assert (sd / "source" / "label.txt").read_text() == "v2"
    assert (sd / "source" / "new_untracked.gd").is_file()
    assert not (sd / "source" / "main.gd").exists()
    assert not (sd / "source" / "ignored.log").exists()
    assert (sd / "source" / "project.godot").read_text().count("_AItelierPreviewProbe") == 1
    assert _git(repo, "status", "--porcelain")  # source worktree still has our edits

    # reload refusals leave previous generation and runtime process intact.
    state_before = read_state(harness, sid)
    pid_before = state_before["runtime"]["pid"]
    manifest_before = (sd / "manifest.json").read_text()
    gen_before = state_before["generation"]
    rec_before = len(record_lines(harness))
    bad_cases = [
        ("evil-link", lambda p: p.symlink_to("/etc/passwd"), "symlink_refused"),
        ("secret.env", lambda p: p.write_text("TOPSECRETVALUE2"), "secret_path_refused"),
    ]
    for name, maker, code in bad_cases:
        p = repo / name
        maker(p)
        cp = cli(harness, "reload", sid)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False and env["status"] == "refused"
        assert env["refusal"]["blocked_by"] == code
        assert "TOPSECRETVALUE2" not in cp.stdout
        assert read_state(harness, sid)["generation"] == gen_before
        assert pid_alive(pid_before)
        assert len(record_lines(harness)) == rec_before
        p.unlink()
    fifo2 = repo / "fifo2"
    os.mkfifo(fifo2)
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "symlink_refused"
    fifo2.unlink()
    assert read_state(harness, sid)["generation"] == gen_before
    assert (sd / "manifest.json").read_text() == manifest_before


# ── 4. reload incremental / stale / syntax / check / web ────────────────────
def test_reload_incremental_stale_syntax_and_check_web(harness):
    repo = make_repo(harness["authorized"], "game", {
        "label.txt": "v1", "a.gd": "extends Node\n", "b.gd": "extends Node\n"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cp = cli(harness, "look", sid)
    look1 = parse_single(cp)
    assert cp.returncode == 0 and look1["evidence"]["state_snapshot"]["label"] == "v1"
    shot1 = look1["evidence"]["screenshots"][0]
    evidence_before = sorted(p.name for p in (sd / "evidence").iterdir())
    rec_before = len(record_lines(harness))

    # source edit -> stale until reload, zero effect.
    (repo / "label.txt").write_text("v2")
    cp = cli(harness, "look", sid)
    stale = parse_single(cp)
    assert cp.returncode != 0 and stale["ok"] is False and stale["status"] == "refused"
    assert stale["refusal"]["blocked_by"] == "stale_generation"
    assert len(record_lines(harness)) == rec_before
    assert sorted(p.name for p in (sd / "evidence").iterdir()) == evidence_before
    assert all(r["status"] != "active" for r in read_slots(harness))

    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True and rel["status"] == "ok"
    assert rel["source"]["generation"] == 2 and rel["result"]["changed"] is True
    assert "label.txt" in rel["result"]["updated"]
    assert rel["result"]["cache"]["reused"] is True
    cp = cli(harness, "look", sid)
    look2 = parse_single(cp)
    assert cp.returncode == 0 and look2["source"]["generation"] == 2
    assert look2["evidence"]["state_snapshot"]["label"] == "v2"
    assert look2["evidence"]["screenshots"][0]["sha256"] != shot1["sha256"]

    # add/update/delete incremental apply; stray unmanifested file is preserved.
    (repo / "new.txt").write_text("new-file")
    (repo / "b.gd").write_text("extends Node\n# changed\n")
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["source"]["generation"] == 3
    assert "new.txt" in rel["result"]["updated"] and "b.gd" in rel["result"]["updated"]
    assert (sd / "source" / "new.txt").read_text() == "new-file"
    (sd / "source" / "stray.txt").write_text("not manifested")
    (repo / "new.txt").unlink()
    (repo / "b.gd").unlink()
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["source"]["generation"] == 4
    assert "new.txt" in rel["result"]["deleted"] and "b.gd" in rel["result"]["deleted"]
    assert not (sd / "source" / "new.txt").exists()
    assert not (sd / "source" / "b.gd").exists()
    assert (sd / "source" / "stray.txt").exists()

    # syntax error: reload fails with res:// file+line, preserves previous gen/process.
    state_before = read_state(harness, sid)
    pid_before = state_before["runtime"]["pid"]
    (repo / "broken.gd").write_text("extends Node\nfunc f():\n\tBROKEN_SYNTAX\n")
    cp = cli(harness, "reload", sid)
    bad = parse_single(cp)
    assert cp.returncode != 0 and bad["ok"] is False and bad["status"] == "failed"
    assert bad["source"]["generation"] == 4
    err0 = bad["result"]["errors"][0]
    assert err0["file"] == "res://broken.gd" and isinstance(err0["line"], int)
    assert "res://broken.gd" in bad["refusal"]["detail"]
    assert not (sd / "source" / "broken.gd").exists()
    assert read_state(harness, sid)["generation"] == 4
    assert read_state(harness, sid)["runtime"]["pid"] == pid_before and pid_alive(pid_before)

    # check reports compile result + runtime_verified=false, does not touch runtime.
    slots_before = read_slots(harness)
    cp = cli(harness, "check", sid)
    chk = parse_single(cp)
    assert cp.returncode != 0 and chk["ok"] is False and chk["status"] == "failed"
    assert chk["result"]["compile_ok"] is False
    assert chk["result"]["runtime_verified"] is False
    assert chk["result"]["errors"][0]["file"] == "res://broken.gd"
    assert read_state(harness, sid)["runtime"]["pid"] == pid_before and pid_alive(pid_before)
    assert read_slots(harness) == slots_before

    # fix -> check passes (compile_ok true, runtime_verified false), reload succeeds.
    (repo / "broken.gd").write_text("extends Node\nfunc f() -> void:\n\tpass\n")
    cp = cli(harness, "check", sid)
    chk = parse_single(cp)
    assert cp.returncode == 0 and chk["ok"] is True and chk["status"] == "ok"
    assert chk["result"]["compile_ok"] is True
    assert chk["result"]["runtime_verified"] is False
    assert chk["result"]["web"] is None
    assert read_state(harness, sid)["runtime"]["pid"] == pid_before and pid_alive(pid_before)
    assert read_slots(harness) == slots_before
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["source"]["generation"] == 5
    cp = cli(harness, "look", sid)
    look5 = parse_single(cp)
    assert cp.returncode == 0 and look5["source"]["generation"] == 5
    assert look5["evidence"]["screenshots"][0]["fresh"] is True

    # check --web exports only inside session evidence, never publishes.
    cp = cli(harness, "check", sid, "--web")
    web = parse_single(cp)
    assert cp.returncode == 0 and web["ok"] is True
    web_res = web["result"]["web"]
    assert web_res["exported"] is True and web_res["published"] is False
    out_dir = Path(web_res["dir"])
    assert out_dir == sd / "evidence" / "web"
    assert (out_dir / "index.html").is_file()
    assert any(f["name"] == "index.html" for f in web_res["files"])
    assert not (repo / "evidence").exists() and not (repo / "web").exists()
    web_records = [r for r in record_lines(harness) if r["kind"] == "web_export"]
    assert web_records and web_records[-1]["output"].startswith(str(out_dir))
    # no active slot remains after check --web
    assert all(r["status"] != "active" for r in read_slots(harness))


# ── 5. cache identity ───────────────────────────────────────────────────────
def test_godot_cache_identity_reuse_and_mismatch(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "c1"})
    sid, env1 = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cache1 = env1["result"]["cache"]
    assert cache1["reused"] is False and cache1["fresh_import"] is True
    assert cache1["identity_mismatch"] is False
    assert re.match(r"^[0-9a-f]{64}$", cache1["cache_key"])
    assert cache1["cache_format"] == "dev-preview-cache/v0"
    ident = json.loads((sd / "cache" / "identity.json").read_text())
    assert ident["cache_key"] == cache1["cache_key"]
    entry = sd / "cache" / "godot_cache"
    assert entry.is_dir() and (entry / "imported").read_text() == "fake-import"
    # sealed read-only cache entry
    for p in [entry, *entry.rglob("*")]:
        if p.is_file():
            assert stat.S_IMODE(p.stat().st_mode) & 0o222 == 0

    def imports_on_source():
        return [r for r in record_lines(harness) if r["kind"] == "import" and
                r.get("project", "").startswith(str(sd / "source"))]

    base_imports = len(imports_on_source())
    assert base_imports >= 1
    # label-only edit reuses the cache, no fresh import on session source.
    (repo / "label.txt").write_text("c2")
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["source"]["generation"] == 2
    assert rel["result"]["cache"]["reused"] is True
    assert rel["result"]["cache"]["fresh_import"] is False
    assert rel["result"]["cache"]["identity_mismatch"] is False
    assert len(imports_on_source()) == base_imports

    # project.godot change + requested reuse -> mismatch, cache replaced, fresh import.
    old_key = cache1["cache_key"]
    pg = repo / "project.godot"
    pg.write_text(pg.read_text() + "\n; config change\n")
    cp = cli(harness, "reload", sid, "--reuse-cache")
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True and rel["source"]["generation"] == 3
    cache = rel["result"]["cache"]
    assert cache["reused"] is False and cache["fresh_import"] is True
    assert cache["identity_mismatch"] is True
    assert cache["code"] == "cache_identity_mismatch"
    assert cache["cache_key"] != old_key
    assert "cache_identity_mismatch" in rel.get("warnings", [])
    assert len(imports_on_source()) == base_imports + 1
    ident2 = json.loads((sd / "cache" / "identity.json").read_text())
    assert ident2["cache_key"] == cache["cache_key"]
    assert ident2["project_config_sha256"] != ident["project_config_sha256"]

    # engine version change + requested reuse -> mismatch + fresh import + restart.
    cp = cli(harness, "reload", sid, "--reuse-cache",
             env_override={"FAKE_GODOT_VERSION": "4.9.0.stable"})
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["source"]["generation"] == 3
    assert rel["runtime"]["verified"] is True
    cache = rel["result"]["cache"]
    assert cache["identity_mismatch"] is True and cache["code"] == "cache_identity_mismatch"
    assert cache["engine_version"] == "4.9.0.stable"
    assert cache["cache_key"] != ident2["cache_key"]
    assert "cache_identity_mismatch" in rel.get("warnings", [])
    assert len(imports_on_source()) == base_imports + 2
    assert rel["result"]["restarted"] is True

    # requested reuse with matching identity succeeds and reuses.
    cp = cli(harness, "reload", sid, "--reuse-cache",
             env_override={"FAKE_GODOT_VERSION": "4.9.0.stable"})
    rel = parse_single(cp)
    assert cp.returncode == 0
    assert rel["result"]["changed"] is False
    assert rel["source"]["generation"] == 3
    assert (rel["result"]["cache"] or {}).get("reused") is True
    assert rel["result"]["cache"]["identity_mismatch"] is False


# ── 6. two-session private isolation ────────────────────────────────────────
def test_two_sessions_private_isolation(harness):
    env2 = {"AITELIER_PREVIEW_SLOTS": "2"}
    repo_a = make_repo(harness["authorized"], "game-a", {"label.txt": "AAA"})
    repo_b = make_repo(harness["authorized"], "game-b", {"label.txt": "BBB"})
    sid_a, _ = start_session(harness, repo_a, **env2)
    sid_b, _ = start_session(harness, repo_b, **env2)
    assert sid_a != sid_b
    sdir_a, sdir_b = session_dir(harness, sid_a), session_dir(harness, sid_b)
    assert (sdir_a / "source" / "label.txt").read_text() == "AAA"
    assert (sdir_b / "source" / "label.txt").read_text() == "BBB"
    assert (sdir_a / "home") != (sdir_b / "home")
    user_before = tree_snapshot(harness["user_home"])
    aitelier_before = tree_snapshot(harness["aitelier_home"])
    cp = cli(harness, "look", sid_a, env_override=env2)
    la = parse_single(cp)
    cp = cli(harness, "look", sid_b, env_override=env2)
    lb = parse_single(cp)
    assert cp.returncode == 0
    assert la["evidence"]["state_snapshot"]["label"] == "AAA"
    assert lb["evidence"]["state_snapshot"]["label"] == "BBB"
    shot_a = Path(la["evidence"]["screenshots"][0]["path"])
    shot_b = Path(lb["evidence"]["screenshots"][0]["path"])
    assert shot_a.parent == sdir_a / "evidence" and shot_b.parent == sdir_b / "evidence"
    assert la["evidence"]["screenshots"][0]["sha256"] != lb["evidence"]["screenshots"][0]["sha256"]
    # each session sees only its own edit/save marker; user save dir untouched.
    save_a = json.loads((sdir_a / "home" / ".local" / "share" / "godot" /
                         "app_userdata" / "preview" / "save.json").read_text())
    save_b = json.loads((sdir_b / "home" / ".local" / "share" / "godot" /
                         "app_userdata" / "preview" / "save.json").read_text())
    assert save_a["label"] == "AAA" and save_b["label"] == "BBB"
    assert harness["sentinel"].read_text() == "USER-SENTINEL"
    assert tree_snapshot(harness["user_home"]) == user_before
    assert tree_snapshot(harness["aitelier_home"]) == aitelier_before
    # logs stay in separate files and never contain the other session's output.
    log_a = parse_single(cli(harness, "logs", sid_a))
    log_b = parse_single(cli(harness, "logs", sid_b))
    text_a = "\n".join(e["tail"] for e in log_a["evidence"]["logs"])
    text_b = "\n".join(e["tail"] for e in log_b["evidence"]["logs"])
    assert "AAA" in text_a and "BBB" not in text_a
    assert "BBB" in text_b and "AAA" not in text_b
    assert all(e["path"].startswith(str(sdir_a / "logs")) for e in log_a["evidence"]["logs"])
    assert all(e["path"].startswith(str(sdir_b / "logs")) for e in log_b["evidence"]["logs"])
    # both source worktrees untouched by preview.
    assert _git(repo_a, "status", "--porcelain") == ""
    assert _git(repo_b, "status", "--porcelain") == ""
    # stopping A leaves B's process and own evidence untouched.
    pid_b = read_state(harness, sid_b)["runtime"]["pid"]
    pid_a = read_state(harness, sid_a)["runtime"]["pid"]
    cp = cli(harness, "stop", sid_a, env_override=env2)
    assert cp.returncode == 0 and not pid_alive(pid_a) and pid_alive(pid_b)
    cp = cli(harness, "look", sid_b, env_override=env2)
    lb2 = parse_single(cp)
    assert cp.returncode == 0 and lb2["evidence"]["state_snapshot"]["label"] == "BBB"
    # cross-owner health exposes no other owner's session and --session refuses.
    cp = cli(harness, "health", env_override={"AITELIER_DEV_PREVIEW_OWNER": "owner-b"})
    other = parse_single(cp)
    assert cp.returncode == 0 and other["ok"] is True
    assert other["result"]["sessions"] == []
    assert sid_a not in cp.stdout and sid_b not in cp.stdout and str(sdir_a) not in cp.stdout
    cp = cli(harness, "health", "--session", sid_b,
             env_override={"AITELIER_DEV_PREVIEW_OWNER": "owner-b"})
    err = parse_single(cp)
    assert cp.returncode != 0 and err["refusal"]["blocked_by"] == "not_authorized"
    assert sid_b not in cp.stdout


# ── 7. slot capacity, queue, timeout, cancel ────────────────────────────────
def test_slot_capacity_queue_timeout_cancel(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "slot"})
    # capacity outside 1..2 is rejected everywhere with zero effect.
    for bad in ("0", "3", "9"):
        cp = cli(harness, "health", env_override={"AITELIER_PREVIEW_SLOTS": bad})
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["code"] == "invalid_slot_capacity"
        assert not harness["state"].exists()

    sid, _ = start_session(harness, repo)
    # capacity 2: two concurrent slots honored, third queues/refuses.
    env2 = {"AITELIER_PREVIEW_SLOTS": "2", "FAKE_WAIT_FRAMES_SEC": "0.01"}
    slow = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 200}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env2}, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    slow2 = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 200}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env2}, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: len([r for r in read_slots(harness) if r["status"] == "active"]) == 2)
        assert sorted(r["slot_id"] for r in read_slots(harness)
                      if r["status"] == "active") == [1, 2]
        cp = cli(harness, "look", sid, "--timeout", "0", env_override=env2)
        busy = parse_single(cp)
        assert cp.returncode != 0 and busy["ok"] is False and busy["status"] == "refused"
        assert busy["refusal"]["blocked_by"] == "preview_render_slot"
        assert busy["refusal"]["code"] == "slot_busy"
        assert busy["refusal"]["queue_allowed"] is False
        assert busy["refusal"]["waited_sec"] == 0.0
        t0 = time.monotonic()
        cp = cli(harness, "look", sid, "--timeout", "0.25", env_override=env2)
        waited = parse_single(cp)
        dt = time.monotonic() - t0
        assert cp.returncode != 0 and waited["ok"] is False
        assert waited["refusal"]["blocked_by"] == "preview_queue_timeout"
        assert waited["refusal"]["code"] == "queue_timeout"
        assert waited["refusal"]["queue_allowed"] is True
        assert waited["refusal"]["waited_sec"] >= 0.15 and dt >= 0.2
        assert read_queue(harness) == []
    finally:
        for pr in (slow, slow2):
            out, err = pr.communicate(timeout=15)
            assert pr.returncode == 0, (pr.returncode, out, err)

    # capacity 1: bounded queue, full queue, queued cancel leaves no row.
    env1 = {"AITELIER_PREVIEW_SLOTS": "1", "AITELIER_PREVIEW_QUEUE_MAX": "1",
            "FAKE_WAIT_FRAMES_SEC": "0.01"}
    holder = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 400}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env1}, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    waiter = None
    try:
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness)))
        # waiter 1 queues (stdin pipe kept open).
        waiter = subprocess.Popen(
            [sys.executable, "-m", "aitelier.dev_preview", "look", sid, "--timeout", "5"],
            cwd=str(REPO_ROOT), env={**harness["env"], **env1},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.PIPE)
        wait_until(lambda: len(read_queue(harness)) == 1)
        assert all(r["status"] != "owner_lost" for r in read_slots(harness))
        # waiter 2 sees bounded queue full immediately.
        cp = cli(harness, "look", sid, "--timeout", "5", env_override=env1)
        full = parse_single(cp)
        assert cp.returncode != 0 and full["ok"] is False
        assert full["refusal"]["blocked_by"] == "preview_queue_full"
        assert full["refusal"]["queue_allowed"] is False
        # disconnect (close stdin pipe) cancels the queued request; no slot row.
        slots_before = [(r["slot_id"], r["owner_id"], r["operation_id"])
                        for r in read_slots(harness) if r["status"] == "active"]
        waiter.stdin.close()
        waiter.stdin = None
        out, err = waiter.communicate(timeout=10)
        cancelled = parse_single(subprocess.CompletedProcess(
            waiter.args, waiter.returncode, out, err))
        assert waiter.returncode != 0 and cancelled["ok"] is False
        assert cancelled["status"] == "refused"
        assert cancelled["refusal"]["code"] == "cancelled"
        assert "cancelled/not rendered" in cancelled["refusal"]["detail"]
        assert cancelled["evidence"]["screenshots"] == []
        assert read_queue(harness) == []
        active_after = [(r["slot_id"], r["owner_id"], r["operation_id"])
                        for r in read_slots(harness) if r["status"] == "active"]
        assert set(active_after).issubset(set(slots_before))
        assert len(active_after) <= len(slots_before)
        # SIGINT on a queued waiter also cancels and clears its queue row.
        waiter2 = subprocess.Popen(
            [sys.executable, "-m", "aitelier.dev_preview", "look", sid, "--timeout", "5"],
            cwd=str(REPO_ROOT), env={**harness["env"], **env1},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL)
        wait_until(lambda: len(read_queue(harness)) == 1)
        waiter2.send_signal(signal.SIGINT)
        out, err = waiter2.communicate(timeout=10)
        cancelled2 = parse_single(subprocess.CompletedProcess(
            waiter2.args, waiter2.returncode, out, err))
        assert waiter2.returncode != 0 and cancelled2["refusal"]["code"] == "cancelled"
        assert read_queue(harness) == []
    finally:
        if waiter is not None and waiter.poll() is None:
            waiter.kill()
        holder.communicate(timeout=15)
    assert holder.returncode == 0

    # SIGINT on a running action: stops own process group, releases slot with
    # reason cancelled/not rendered, claims no rendered result.
    unrelated = subprocess.Popen(["sleep", "60"])
    runner = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 600}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env1},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness)))
        state_before = read_state(harness, sid)
        pids_before = [p["pid"] for p in state_before["runtime"]["processes"]]
        assert all(pid_alive(p) for p in pids_before)
        shots_before = sorted(p.name for p in (session_dir(harness, sid) / "evidence").iterdir())
        runner.send_signal(signal.SIGINT)
        out, err = runner.communicate(timeout=15)
        cancelled = parse_single(subprocess.CompletedProcess(
            runner.args, runner.returncode, out, err))
        assert runner.returncode == 130 and cancelled["ok"] is False
        assert cancelled["status"] == "refused"
        assert cancelled["refusal"]["code"] == "cancelled"
        assert "cancelled/not rendered" in cancelled["refusal"]["detail"]
        assert cancelled["evidence"]["screenshots"] == []
        assert sorted(p.name for p in (session_dir(harness, sid) / "evidence").iterdir()) == shots_before
        rows = read_slots(harness)
        assert all(r["status"] != "active" for r in rows)
        slot1 = [r for r in rows if r["slot_id"] == 1][0]
        assert slot1["status"] == "released"
        assert slot1["reason"] == "cancelled/not rendered"
        state_after = read_state(harness, sid)
        assert state_after["runtime"]["state"] == "stopped"
        for p in pids_before:
            assert not pid_alive(p), p
        assert pid_alive(unrelated.pid)
    finally:
        unrelated.kill()
        unrelated.wait()
        if runner.poll() is None:
            runner.kill()


# ── 7b. queue FIFO fairness and expired-row reclamation ────────────────────
def test_queue_fifo_admission_and_expired_row_reclaim(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "fifo"})
    sid, _ = start_session(harness, repo)
    env_q = {"AITELIER_PREVIEW_SLOTS": "1", "AITELIER_PREVIEW_QUEUE_MAX": "4",
             "AITELIER_PREVIEW_QUEUE_WAIT_SEC": "10", "FAKE_WAIT_FRAMES_SEC": "0.01"}
    procs: list[subprocess.Popen] = []

    def spawn(*args, env=None):
        pr = subprocess.Popen(
            [sys.executable, "-m", "aitelier.dev_preview", *args],
            cwd=str(REPO_ROOT), env={**harness["env"], **(env or env_q)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL)
        procs.append(pr)
        return pr

    def result(pr, out, err):
        return parse_single(subprocess.CompletedProcess(pr.args, pr.returncode, out, err))

    def frozen_holder(env):
        holder = spawn("play", sid, "--actions",
                       json.dumps([{"type": "wait_frames", "frames": 80}]), env=env)
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness)))
        os.kill(holder.pid, signal.SIGSTOP)  # freeze while it owns the slot
        return holder

    def release_holder(holder):
        os.kill(holder.pid, signal.SIGCONT)
        out, err = holder.communicate(timeout=15)
        assert holder.returncode == 0, (out, err)

    try:
        # --- FIFO: a queued waiter is admitted before a later arrival, even
        # when the slot is free in the window before the queued waiter polls. ---
        holder = frozen_holder(env_q)
        waiter1 = spawn("play", sid, "--actions",
                        json.dumps([{"type": "wait_frames", "frames": 120}]),
                        env={**env_q, "AITELIER_PREVIEW_QUEUE_MAX": "4"})
        wait_until(lambda: len(read_queue(harness)) == 1)
        os.kill(waiter1.pid, signal.SIGSTOP)  # frozen queued waiter, row remains
        release_holder(holder)
        wait_until(lambda: all(r["status"] != "active" for r in read_slots(harness)))
        queued1 = read_queue(harness)
        assert len(queued1) == 1
        # A no-queue caller cannot jump the queued waiter or the free slot.
        cp = cli(harness, "look", sid, "--timeout", "0", env_override=env_q)
        busy = parse_single(cp)
        assert cp.returncode != 0 and busy["refusal"]["code"] == "slot_busy"
        assert busy["refusal"]["queue_allowed"] is False
        assert all(r["status"] != "active" for r in read_slots(harness))
        # A later arrival while the slot is free must enqueue behind waiter1.
        waiter2 = spawn("look", sid, "--timeout", "10")
        wait_until(lambda: len(read_queue(harness)) == 2)
        assert all(r["status"] != "active" for r in read_slots(harness))
        assert [r["id"] for r in read_queue(harness)] == sorted(
            r["id"] for r in read_queue(harness))
        # Resume waiter1: it claims FIRST (its action is "play", not waiter2's
        # "look"), while waiter2 stays queued behind it.
        os.kill(waiter1.pid, signal.SIGCONT)
        active = wait_until(lambda: next(
            (r for r in read_slots(harness) if r["status"] == "active"), None))
        assert active["action"] == "play"
        assert len(read_queue(harness)) == 1
        out1, err1 = waiter1.communicate(timeout=15)
        out2, err2 = waiter2.communicate(timeout=15)
        assert waiter1.returncode == 0, (out1, err1)
        assert waiter2.returncode == 0, (out2, err2)
        e1 = result(waiter1, out1, err1)
        e2 = result(waiter2, out2, err2)
        assert e1["ok"] is True and e2["ok"] is True
        assert e1["slot"]["slot_id"] == 1 and e2["slot"]["slot_id"] == 1
        assert read_queue(harness) == []

        # --- expired dead waiter row is reclaimed so queue capacity is freed ---
        env_one = dict(env_q, AITELIER_PREVIEW_QUEUE_MAX="1")
        holder2 = frozen_holder(env_one)
        dead = spawn("look", sid, "--timeout", "0.3", env=env_one)
        wait_until(lambda: len(read_queue(harness)) == 1)
        stale = read_queue(harness)[0]
        os.kill(dead.pid, signal.SIGKILL)
        dead.wait(timeout=5)
        # SIGKILL leaves the queue row until its expires_at passes.
        assert len(read_queue(harness)) == 1
        wait_until(lambda: time.time() >= float(stale["expires_at"]) + 0.03,
                   timeout=3)
        assert len(read_queue(harness)) == 1  # no out-of-band mutation
        # The next admission prunes the expired row and queues itself (queue_max
        # is 1, so a non-pruning implementation would refuse preview_queue_full).
        new_waiter = spawn("look", sid, "--timeout", "8", env=env_one)
        wait_until(lambda: len(read_queue(harness)) == 1 and
                   read_queue(harness)[0]["waiter_id"] != stale["waiter_id"],
                   timeout=3)
        rows = read_queue(harness)
        assert len(rows) == 1 and rows[0]["waiter_id"] != stale["waiter_id"]
        release_holder(holder2)
        outn, errn = new_waiter.communicate(timeout=15)
        assert new_waiter.returncode == 0, (outn, errn)
        en = result(new_waiter, outn, errn)
        assert en["ok"] is True and en["slot"]["slot_id"] == 1
        assert read_queue(harness) == []
        health = parse_single(cli(harness, "health", env_override=env_one))
        assert health["result"]["slots"]["queue_count"] == 0

        # --- a still-running waiter whose own row expired while waiting gets
        # queue_timeout (not cancelled).  Slow poll interval forces the row to
        # be pruned before the waiter's next poll. ---
        holder3 = frozen_holder(env_one)
        slow_env = dict(env_one, AITELIER_DEV_PREVIEW_SLOT_POLL_SEC="0.5")
        expired_waiter = spawn("look", sid, "--timeout", "0.3", env=slow_env)
        wait_until(lambda: len(read_queue(harness)) == 1)
        oute, erre = expired_waiter.communicate(timeout=8)
        assert expired_waiter.returncode != 0
        ee = result(expired_waiter, oute, erre)
        assert ee["ok"] is False and ee["status"] == "refused"
        assert ee["refusal"]["code"] == "queue_timeout"
        assert ee["refusal"]["blocked_by"] == "preview_queue_timeout"
        assert ee["evidence"]["screenshots"] == []
        assert read_queue(harness) == []
        release_holder(holder3)
        assert read_queue(harness) == []
    finally:
        for pr in procs:
            if pr.poll() is None:
                try:
                    os.kill(pr.pid, signal.SIGCONT)
                except OSError:
                    pass
                try:
                    pr.kill()
                except OSError:
                    pass
            try:
                pr.wait(timeout=5)
            except Exception:
                pass


# ── 8. lease heartbeat and own-process-only reclamation ─────────────────────
def test_slot_lease_heartbeat_and_reclamation(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "lease"})
    sid, _ = start_session(harness, repo)
    # Create ledger schema with a normal look first.
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0
    sd = session_dir(harness, sid)

    # heartbeat renews a short lease past its nominal expiry while active.
    env_hb = {"AITELIER_PREVIEW_LEASE_SEC": "0.4", "AITELIER_PREVIEW_HEARTBEAT_SEC": "0.1",
              "FAKE_WAIT_FRAMES_SEC": "0.01"}
    slow = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 250}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env_hb},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness)))
        first = [r for r in read_slots(harness) if r["status"] == "active"][0]
        time.sleep(0.7)  # longer than nominal 0.4s lease
        row = [r for r in read_slots(harness) if r["status"] == "active"][0]
        assert row["lease_expires_at"] > first["lease_expires_at"]
        assert row["heartbeat_at"] > first["heartbeat_at"]
        cp = cli(harness, "look", sid, "--timeout", "0", env_override=env_hb)
        busy = parse_single(cp)
        assert cp.returncode != 0 and busy["refusal"]["code"] == "slot_busy"
        assert all(r["status"] != "owner_lost" for r in read_slots(harness))
    finally:
        slow.communicate(timeout=15)
    assert slow.returncode == 0

    # Expired row whose recorded process is proven gone (same boot) is reclaimed.
    dead = subprocess.Popen(["true"])
    dead.wait()
    now = time.time()
    write_slot(harness, slot_id=1, status="active", owner_id="dp-slot-dead",
               worker_id="worker-1", session_id="dp_aaaaaaaaaaaaaaaa", pid=dead.pid,
               boot_id=boot_id(), process_start_ticks="1", lease_expires_at=now - 5,
               heartbeat_at=now - 10, generation=1, reason=None,
               operation_id="op-dead", action="look", started_at=now - 10, ended_at=None)
    cp = cli(harness, "look", sid, "--timeout", "0")
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True and env["slot"]["slot_id"] == 1
    row = read_slots(harness)[0]
    assert row["session_id"] == sid and row["status"] == "released"
    assert row["reason"] == "completed"

    # Live recorded process with matching identity must never be killed: needs reconciliation.
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        ticks = proc_start_ticks(sleeper.pid)
        write_slot(harness, slot_id=1, status="active", owner_id="dp-slot-live",
                   worker_id="worker-1", session_id="dp_bbbbbbbbbbbbbbbb",
                   pid=sleeper.pid, boot_id=boot_id(), process_start_ticks=ticks,
                   lease_expires_at=time.time() - 5, heartbeat_at=time.time() - 10,
                   generation=1, reason=None, operation_id="op-live", action="look",
                   started_at=time.time() - 10, ended_at=None)
        cp = cli(harness, "look", sid, "--timeout", "0")
        err = parse_single(cp)
        assert cp.returncode != 0 and err["ok"] is False and err["status"] == "refused"
        assert err["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
        assert err["refusal"]["needs_reconciliation"] is True
        assert pid_alive(sleeper.pid)
        row = read_slots(harness)[0]
        assert row["status"] == "owner_lost"
        # Unknown identity (foreign boot id) also needs reconciliation, never killed.
        write_slot(harness, slot_id=1, status="active", owner_id="dp-slot-foreign",
                   worker_id="worker-1", session_id="dp_cccccccccccccccc",
                   pid=sleeper.pid, boot_id="foreign-boot-id", process_start_ticks=ticks,
                   lease_expires_at=time.time() - 5, heartbeat_at=time.time() - 10,
                   generation=1, reason=None, operation_id="op-foreign", action="look",
                   started_at=time.time() - 10, ended_at=None)
        cp = cli(harness, "look", sid, "--timeout", "0")
        err = parse_single(cp)
        assert cp.returncode != 0 and err["refusal"]["needs_reconciliation"] is True
        assert pid_alive(sleeper.pid)
        # Missing start identity (unknown) also needs reconciliation.
        write_slot(harness, slot_id=1, status="active", owner_id="dp-slot-unknown",
                   worker_id="worker-1", session_id="dp_dddddddddddddddd",
                   pid=sleeper.pid, boot_id=boot_id(), process_start_ticks=None,
                   lease_expires_at=time.time() - 5, heartbeat_at=time.time() - 10,
                   generation=1, reason=None, operation_id="op-unknown", action="look",
                   started_at=time.time() - 10, ended_at=None)
        cp = cli(harness, "look", sid, "--timeout", "0")
        err = parse_single(cp)
        assert cp.returncode != 0 and err["refusal"]["needs_reconciliation"] is True
        assert pid_alive(sleeper.pid)
        # health reports the owner_lost row without exposing foreign session ids.
        cp = cli(harness, "health")
        health = parse_single(cp)
        assert health["result"]["slots"]["owner_lost"] == 1
        assert "dp_dddddddddddddddd" not in cp.stdout
        # An unexpired active row is simply busy, not reclaimed.
        write_slot(harness, slot_id=1, status="active", owner_id="dp-slot-busy",
                   worker_id="worker-1", session_id="dp_eeeeeeeeeeeeeeee",
                   pid=sleeper.pid, boot_id=boot_id(), process_start_ticks=ticks,
                   lease_expires_at=time.time() + 50, heartbeat_at=time.time(),
                   generation=1, reason=None, operation_id="op-busy", action="look",
                   started_at=time.time(), ended_at=None)
        cp = cli(harness, "look", sid, "--timeout", "0")
        busy = parse_single(cp)
        assert cp.returncode != 0 and busy["refusal"]["code"] == "slot_busy"
        assert busy["refusal"]["owner_kind"] == "active"
        assert pid_alive(sleeper.pid)
    finally:
        sleeper.kill()
        sleeper.wait()
    # formal ledger was never touched by preview slot operations.
    assert formal_rows(harness["owners_db"]) == []


# ── 9. formal demand parks and restores ─────────────────────────────────────
def test_formal_demand_parks_and_restores(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "formal"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cp = cli(harness, "look", sid)
    env1 = parse_single(cp)
    assert cp.returncode == 0
    pid1 = env1["runtime"]["pid"]
    assert pid_alive(pid1)
    shots_before = len(evidence_shots(harness, sid))

    formal_insert(harness["owners_db"], "active")
    formal_before = formal_rows(harness["owners_db"])
    cp = cli(harness, "look", sid)
    parked = parse_single(cp)
    assert cp.returncode != 0 and parked["ok"] is False and parked["status"] == "parked"
    assert parked["refusal"]["blocked_by"] == "formal_render_owner"
    assert parked["refusal"]["owner_kind"] == "active"
    assert parked["refusal"]["owner_id"] == "formal-owner-1"
    assert parked["evidence"]["screenshots"] == []
    assert len(evidence_shots(harness, sid)) == shots_before
    assert not pid_alive(pid1)
    state = read_state(harness, sid)
    assert state["runtime"]["state"] == "parked" and state["runtime"]["pid"] is None
    assert state["generation"] == 1
    assert (sd / "source" / "label.txt").read_text() == "formal"
    assert (sd / "manifest.json").is_file() and (sd / "cache" / "identity.json").is_file()
    assert formal_rows(harness["owners_db"]) == formal_before
    cp = cli(harness, "health")
    health = parse_single(cp)
    assert health["result"]["formal_render_owner_active"] is True
    assert health["result"]["formal"]["formal_demand"] is True

    # clear formal demand -> look restores own generation (same generation).
    formal_clear(harness["owners_db"])
    cp = cli(harness, "look", sid)
    restored = parse_single(cp)
    assert cp.returncode == 0 and restored["ok"] is True
    assert restored["source"]["generation"] == 1
    assert restored["runtime"]["verified"] is True
    assert restored["evidence"]["state_snapshot"]["label"] == "formal"
    new_pid = restored["runtime"]["pid"]
    assert new_pid != pid1 and pid_alive(new_pid)
    assert len(evidence_shots(harness, sid)) == shots_before + 1
    assert formal_rows(harness["owners_db"]) == []
    # formal demand present -> reload parks and keeps old generation/source even
    # when the source worktree changed.
    formal_insert(harness["owners_db"], "active")
    (repo / "label.txt").write_text("formal-v2")
    cp = cli(harness, "reload", sid)
    parked_rel = parse_single(cp)
    assert cp.returncode != 0 and parked_rel["status"] == "parked"
    assert parked_rel["source"]["generation"] == 1
    assert (sd / "source" / "label.txt").read_text() == "formal"
    formal_clear(harness["owners_db"])
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["source"]["generation"] == 2
    cp = cli(harness, "look", sid)
    l2 = parse_single(cp)
    assert l2["evidence"]["state_snapshot"]["label"] == "formal-v2"

    # owner_lost formal row also parks (needs_reconciliation true).
    formal_insert(harness["owners_db"], "owner_lost", owner_id="formal-owner-2")
    cp = cli(harness, "look", sid)
    parked2 = parse_single(cp)
    assert cp.returncode != 0 and parked2["status"] == "parked"
    assert parked2["refusal"]["blocked_by"] == "formal_render_owner"
    assert parked2["refusal"]["owner_kind"] == "owner_lost"
    assert parked2["refusal"]["needs_reconciliation"] is True
    formal_clear(harness["owners_db"])

    # held deployment-admission fence parks; preview only read-probes it.
    lock_bytes_before = harness["lock"].read_bytes()
    lock_mtime_before = harness["lock"].stat().st_mtime_ns
    fd = os.open(str(harness["lock"]), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cp = cli(harness, "look", sid)
        fence = parse_single(cp)
        assert cp.returncode != 0 and fence["status"] == "parked"
        assert fence["refusal"]["blocked_by"] == "deployment_fence"
        # our exclusive lock is still held (preview did not release/relax it).
        probe_fd = os.open(str(harness["lock"]), os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)
        cp = cli(harness, "health")
        assert parse_single(cp)["result"]["deployment_fence_held"] is True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert harness["lock"].read_bytes() == lock_bytes_before
    assert harness["lock"].stat().st_mtime_ns == lock_mtime_before
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True

    # missing/unreadable formal ledger or fence is fail-closed demand present.
    cp = cli(harness, "look", sid, env_override={
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(harness["root"] / "missing.sqlite3")})
    missing_db = parse_single(cp)
    assert cp.returncode != 0 and missing_db["status"] == "parked"
    assert missing_db["refusal"]["blocked_by"] == "formal_render_owner"
    cp = cli(harness, "look", sid, env_override={
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(harness["root"] / "missing.lock")})
    missing_lock = parse_single(cp)
    assert cp.returncode != 0 and missing_lock["status"] == "parked"
    assert missing_lock["refusal"]["blocked_by"] == "deployment_fence"
    assert not (harness["root"] / "missing.sqlite3").exists()
    assert not (harness["root"] / "missing.lock").exists()
    # restore succeeds after missing-path park
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0

    # formal demand appearing mid-action stops own process group, releases the
    # held preview slot with reason formal_demand_parked, claims no result.
    formal_clear(harness["owners_db"])
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0
    gen_now = read_state(harness, sid)["generation"]
    shots_mid = len(evidence_shots(harness, sid))
    holder_pid = read_state(harness, sid)["runtime"]["pid"]
    runner = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 600}])],
        cwd=str(REPO_ROOT), env=harness["env"], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness)))
        formal_insert(harness["owners_db"], "active")
        out, err = runner.communicate(timeout=15)
        mid = parse_single(subprocess.CompletedProcess(runner.args, runner.returncode, out, err))
        assert runner.returncode != 0 and mid["ok"] is False and mid["status"] == "parked"
        assert mid["refusal"]["blocked_by"] == "formal_render_owner"
        assert mid["evidence"]["screenshots"] == []
        assert len(evidence_shots(harness, sid)) == shots_mid
        assert not pid_alive(holder_pid)
        assert read_state(harness, sid)["runtime"]["state"] == "parked"
        slot1 = [r for r in read_slots(harness) if r["slot_id"] == 1][0]
        assert slot1["status"] == "released" and slot1["reason"] == "formal_demand_parked"
        assert formal_rows(harness["owners_db"])[0]["status"] == "active"
    finally:
        if runner.poll() is None:
            runner.kill()
    formal_clear(harness["owners_db"])
    cp = cli(harness, "look", sid)
    restored_mid = parse_single(cp)
    assert cp.returncode == 0 and restored_mid["source"]["generation"] == gen_now


# ── 10. stop, idempotence, logs bounds ──────────────────────────────────────
def test_stop_idempotent_health_and_logs_bounds(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "stopme"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0
    state = read_state(harness, sid)
    pids = [p["pid"] for p in state["runtime"]["processes"]]
    assert len(pids) >= 2 and all(pid_alive(p) for p in pids)
    unrelated = subprocess.Popen(["sleep", "60"])
    try:
        cp = cli(harness, "stop", sid)
        st = parse_single(cp)
        assert cp.returncode == 0 and st["ok"] is True and st["status"] == "stopped"
        assert st["result"]["stopped"] is True
        assert st["result"]["already_stopped"] is False
        assert st["result"]["residual_processes"] == []
        assert not any(pid_alive(p) for p in pids)
        assert pid_alive(unrelated.pid)
        # workspace/saves/evidence preserved after stop
        for sub in ("source", "home", "evidence", "cache", "manifest.json", "state.json"):
            assert (sd / sub).exists(), sub
        assert read_state(harness, sid)["runtime"]["state"] == "stopped"
        # idempotent stop
        cp = cli(harness, "stop", sid)
        st2 = parse_single(cp)
        assert cp.returncode == 0 and st2["ok"] is True and st2["status"] == "stopped"
        assert st2["result"]["already_stopped"] is True
        assert st2["result"]["residual_processes"] == []
        # look after stop fails runtime_absent with no fresh screenshot.
        shots_before = len(evidence_shots(harness, sid))
        cp = cli(harness, "look", sid)
        absent = parse_single(cp)
        assert cp.returncode != 0 and absent["ok"] is False and absent["status"] == "failed"
        assert absent["refusal"]["blocked_by"] == "runtime_absent"
        assert absent["evidence"]["screenshots"] == []
        assert len(evidence_shots(harness, sid)) == shots_before
        # reload restarts the own process from the preserved workspace.
        cp = cli(harness, "reload", sid)
        rel = parse_single(cp)
        assert cp.returncode == 0 and rel["result"]["changed"] is False
        assert rel["result"]["restarted"] is True
        assert rel["runtime"]["verified"] is True
        assert rel["source"]["generation"] == 1
        cp = cli(harness, "look", sid)
        assert cp.returncode == 0 and parse_single(cp)["ok"] is True
    finally:
        unrelated.kill()
        unrelated.wait()

    # logs: bounded tails from own logs only; requested tail capped.
    stdout_log = sd / "logs" / "stdout.log"
    stderr_log = sd / "logs" / "stderr.log"
    with stdout_log.open("ab") as fh:
        fh.write(b"A" * 20000 + b"TAIL_MARKER")
    with stderr_log.open("ab") as fh:
        fh.write(b"E" * 10000 + b"STDERR_MARKER")
    cp = cli(harness, "logs", sid, "--stream", "stdout", "--tail", "100")
    logs = parse_single(cp)
    assert cp.returncode == 0 and logs["ok"] is True
    entries = logs["evidence"]["logs"]
    assert len(entries) == 1 and entries[0]["stream"] == "stdout"
    assert entries[0]["bytes"] >= 20000
    assert entries[0]["truncated"] is True
    assert entries[0]["tail"].endswith("TAIL_MARKER")
    assert len(entries[0]["tail"].encode("utf-8")) <= 100
    assert logs["result"]["tail_bytes"] == 100
    cp = cli(harness, "logs", sid, "--stream", "stderr", "--tail", "999999")
    logs = parse_single(cp)
    assert logs["result"]["tail_bytes"] == 4096
    e = logs["evidence"]["logs"][0]
    assert e["stream"] == "stderr" and "STDERR_MARKER" in e["tail"]
    assert len(e["tail"].encode("utf-8")) <= 4096
    assert "TAIL_MARKER" not in e["tail"]

    # health on a fresh state root reports zero sessions and creates nothing.
    fresh_state = harness["root"] / "fresh-state"
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(fresh_state)})
    fresh = parse_single(cp)
    assert cp.returncode == 0 and fresh["ok"] is True
    assert fresh["result"]["sessions"] == []
    assert fresh["result"]["slots"]["used"] == 0
    assert fresh["result"]["slots"]["queue_count"] == 0
    assert not fresh_state.exists()
    cp = cli(harness, "health", "--session", sid)
    hs = parse_single(cp)
    assert hs["ok"] is True and hs["result"]["sessions"][0]["session_id"] == sid


# ── 11. envelope bound, web check under formal demand ───────────────────────
def test_envelope_bounds_and_web_check_formal_park(harness):
    repo = make_repo(harness["authorized"], "game", {
        "label.txt": "blob", "state_blob.txt": "B" * 100000})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cp = cli(harness, "play", sid, "--actions",
             json.dumps([{"type": "wait_frames", "frames": 1}]))
    bounded = parse_single(cp)
    assert cp.returncode == 0 and bounded["ok"] is True
    assert len(cp.stdout.encode("utf-8")) <= 16384
    assert bounded["limits"].get("truncated") is True
    assert bounded["evidence"]["screenshots"] and bounded["evidence"]["screenshots"][0]["fresh"] is True
    assert bounded["evidence"]["screenshots"][0]["path"].endswith(".png")
    assert "data:image" not in cp.stdout
    # big log tail still bounded in look/play envelope.
    with (sd / "logs" / "stderr.log").open("ab") as fh:
        fh.write(b"Z" * 30000)
    cp = cli(harness, "look", sid)
    look = parse_single(cp)
    assert cp.returncode == 0 and len(cp.stdout.encode("utf-8")) <= 16384
    for e in look["evidence"]["logs"]:
        assert len(e["tail"].encode("utf-8")) <= 512

    # check --web under formal demand parks and exports nothing.
    formal_insert(harness["owners_db"], "active")
    web_before = len([r for r in record_lines(harness) if r["kind"] == "web_export"])
    cp = cli(harness, "check", sid, "--web")
    parked = parse_single(cp)
    assert cp.returncode != 0 and parked["status"] == "parked"
    assert parked["refusal"]["blocked_by"] == "formal_render_owner"
    assert len([r for r in record_lines(harness) if r["kind"] == "web_export"]) == web_before
    formal_clear(harness["owners_db"])
    cp = cli(harness, "check", sid, "--web")
    web = parse_single(cp)
    assert cp.returncode == 0 and web["ok"] is True
    assert web["result"]["web"]["exported"] is True
    assert web["result"]["web"]["published"] is False
    assert Path(web["result"]["web"]["dir"]) == sd / "evidence" / "web"
    assert _git(repo, "status", "--porcelain") == ""


def test_external_runtime_kill_fails_until_reload_restarts_own_process(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "kill"})
    sid, _ = start_session(harness, repo)
    cp = cli(harness, "look", sid)
    ok = parse_single(cp)
    assert cp.returncode == 0
    pid = ok["runtime"]["pid"]
    pids_before = [p["pid"] for p in read_state(harness, sid)["runtime"]["processes"]]
    os.kill(pid, signal.SIGKILL)
    wait_until(lambda: not pid_alive(pid), timeout=5)
    shots_before = len(evidence_shots(harness, sid))
    cp = cli(harness, "look", sid)
    dead = parse_single(cp)
    assert cp.returncode != 0 and dead["ok"] is False and dead["status"] == "failed"
    assert dead["refusal"]["blocked_by"] == "runtime_absent"
    assert dead["evidence"]["screenshots"] == []
    assert len(evidence_shots(harness, sid)) == shots_before
    state = read_state(harness, sid)
    assert state["runtime"]["state"] == "stopped"
    # no recorded own helper process (e.g. display helper) is left behind
    assert not any(pid_alive(p) for p in pids_before)
    # reload restarts only this session's own process and keeps the generation
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["result"]["changed"] is False
    assert rel["result"]["restarted"] is True
    assert rel["source"]["generation"] == 1
    assert rel["runtime"]["verified"] is True and rel["runtime"]["pid"] != pid
    cp = cli(harness, "look", sid)
    fresh = parse_single(cp)
    assert cp.returncode == 0 and fresh["evidence"]["screenshots"][0]["fresh"] is True


# ── 12. unit witnesses: rollback, traversal, action validation ──────────────
def test_apply_rollback_and_validation_units(harness, monkeypatch, tmp_path):
    from aitelier.dev_preview import source as src_mod
    from aitelier.dev_preview.config import load_config
    from aitelier.dev_preview.session import validate_actions

    for bad in ("../x", "/etc/passwd", "a//b", "a/./b", "", "a/../b"):
        with pytest.raises(Exception) as exc:
            src_mod.validate_relpath(bad)
        assert getattr(exc.value, "blocked_by", "") in ("source_boundary",)
    # is_secret_path via Config from harness env
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(harness["state"]))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS",
                       str(harness["authorized"]))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB", str(harness["owners_db"]))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK", str(harness["lock"]))
    monkeypatch.delenv("GODOT_LIFECYCLE_DB", raising=False)
    monkeypatch.delenv("GODOT_DEPLOYMENT_LOCK", raising=False)
    monkeypatch.setenv("AITELIER_PREVIEW_SLOTS", "1")
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_SECRET_PATTERNS",
                       "custom-deny.dat,private/*.cfg")
    cfg = load_config()
    assert src_mod.is_secret_path(".env", cfg)
    assert src_mod.is_secret_path("keys/id_rsa", cfg)
    assert src_mod.is_secret_path("custom-deny.dat", cfg)
    assert src_mod.is_secret_path("private/app.cfg", cfg)
    assert not src_mod.is_secret_path("assets/hero.png", cfg)

    # stop_runtime never kills an unverified/foreign recorded process and
    # reports it as residual instead of a silent success.
    from aitelier.dev_preview.runtime import stop_runtime
    foreign = {"role": "godot", "pid": os.getpid(), "pgid": os.getpgrp(),
               "boot_id": "foreign-boot-id", "process_start_ticks": "1"}
    stop_res = stop_runtime(cfg, {"state": "running", "pid": os.getpid(),
                                  "processes": [foreign]})
    assert stop_res["stopped"] is False
    assert stop_res["residual_processes"]
    assert stop_res["residual_processes"][0]["status"] == "unknown"
    assert pid_alive(os.getpid())
    assert stop_runtime(cfg, {"state": "stopped", "processes": []}) == {
        "stopped": True, "residual_processes": [], "killed": False}

    # action schema bounds and refusals
    assert validate_actions('[{"type":"key","key":"space"}]', cfg) == [
        {"type": "key", "key": "space"}]
    for bad in (
        '{"type":"shell","cmd":"rm -rf /"}',
        '[{"type":"script","path":"/tmp/x"}]',
        '[{"type":"eval","expr":"1"}]',
        '[{"type":"look","capture_path":"/tmp/x.png"}]',
        '[{"type":"key","key":"../../x"}]',
        '[{"type":"wait_frames","frames":9999}]',
        '[{"type":"mouse_move","x":-1,"y":0}]',
        json.dumps([{"type": "wait_frames", "frames": 1}] * (cfg.action_max + 1)),
        'not json',
    ):
        with pytest.raises(Exception) as exc:
            validate_actions(bad, cfg)
        assert getattr(exc.value, "blocked_by", "") == "invalid_action"

    # apply_sync rollback after partial write failure + delete only manifested.
    source_root = tmp_path / "source"
    source_root.mkdir()
    old_entries = [
        {"path": "a.txt", "kind": "file", "mode": 0o644, "size": 3, "sha256": "x"},
        {"path": "b.txt", "kind": "file", "mode": 0o644, "size": 3, "sha256": "y"},
        {"path": "gone.txt", "kind": "file", "mode": 0o644, "size": 3, "sha256": "z"},
    ]
    (source_root / "a.txt").write_text("old-a")
    (source_root / "b.txt").write_text("old-b")
    (source_root / "gone.txt").write_text("old-gone")
    (source_root / "stray.txt").write_text("stray")
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "a.txt").write_text("new-a")
    (staged / "b.txt").write_text("new-b")
    (staged / "added.txt").write_text("new-a")
    new_entries = [
        {"path": "a.txt", "kind": "file", "mode": 0o644, "size": 5,
         "sha256": hashlib.sha256(b"new-a").hexdigest()},
        {"path": "b.txt", "kind": "file", "mode": 0o644, "size": 5,
         "sha256": hashlib.sha256(b"new-b").hexdigest()},
        {"path": "added.txt", "kind": "file", "mode": 0o644, "size": 5,
         "sha256": hashlib.sha256(b"new-a").hexdigest()},
    ]

    # fail on second write -> rollback restores every touched previous file.
    real_write = src_mod._apply_write
    calls = {"n": 0}
    def failing_write(path, data, mode):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated write failure")
        return real_write(path, data, mode)
    monkeypatch.setattr(src_mod, "_apply_write", failing_write)
    with pytest.raises(Exception) as exc:
        src_mod.apply_sync(source_root, old_entries, new_entries, staged)
    assert getattr(exc.value, "blocked_by", "") == "source_boundary"
    assert (source_root / "a.txt").read_text() == "old-a"
    assert (source_root / "b.txt").read_text() == "old-b"
    assert (source_root / "gone.txt").read_text() == "old-gone"
    assert not (source_root / "added.txt").exists()
    monkeypatch.setattr(src_mod, "_apply_write", real_write)

    # successful apply updates/adds, deletes only previously manifested path,
    # preserves an unmanifested stray file.
    diff = src_mod.apply_sync(source_root, old_entries, new_entries, staged)
    assert diff["updated"] == ["a.txt", "added.txt", "b.txt"]
    assert diff["deleted"] == ["gone.txt"]
    assert (source_root / "a.txt").read_text() == "new-a"
    assert (source_root / "b.txt").read_text() == "new-b"
    assert (source_root / "added.txt").read_text() == "new-a"
    assert not (source_root / "gone.txt").exists()
    assert (source_root / "stray.txt").read_text() == "stray"
