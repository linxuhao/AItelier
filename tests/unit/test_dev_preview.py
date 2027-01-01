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
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SID_RE = re.compile(r"^dp_[0-9a-f]{16}$")
UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

FAKE_GODOT = r"""#!/usr/bin/env python3
import hashlib, json, os, signal, struct, sys, time, zlib
from pathlib import Path

CONFIG_PATH = Path(@CONFIG@)
STATE_PATH = Path(@FAKE_STATE@)

def load_cfg():
    try:
        data = json.loads(CONFIG_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def record(kind, extra=None):
    cfg = load_cfg()
    path = cfg.get("record")
    if not path:
        return
    env_snapshot = {k: os.environ.get(k) for k in (
        "HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR",
        "DISPLAY", "GODOT_RENDER_BACKEND", "AITELIER_DEV_PREVIEW_GENERATION",
        "AITELIER_DEV_PREVIEW_CONTROL_DIR", "AITELIER_TEST_SECRET_TOKEN")}
    entry = {"kind": kind, "argv": sys.argv[1:],
             "env": env_snapshot,
             "env_keys": sorted(os.environ.keys())}
    if extra:
        entry.update(extra)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")

def project_from_argv(argv):
    if "--path" in argv:
        return Path(argv[argv.index("--path") + 1])
    return None

def scan_broken(proj, skip_preload_only=False):
    errors = []
    for p in sorted(proj.rglob("*.gd")):
        if ".godot" in p.parts or p.name in ("_aitelier_preview_probe.gd", "__parse_all.gd"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if skip_preload_only and "# preload-only" in text:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if "BROKEN_SYNTAX" in line:
                msg = 'Unexpected token "BROKEN_SYNTAX": ' + line.strip()[:20000]
                errors.append((p.relative_to(proj).as_posix(), i, msg))
    return errors

def emit_parse_errors(errors):
    for rel, line, msg in errors:
        sys.stderr.write("SCRIPT ERROR: Parse Error: %s\n" % msg)
        sys.stderr.write("          at: GDScript::reload (res://%s:%d)\n" % (rel, line))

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

def assets_digest(proj):
    h = hashlib.sha256()
    for p in sorted(proj.rglob("*")):
        rel = p.relative_to(proj).as_posix()
        if ".godot" in p.parts or ".git" in p.parts or p.name in (
                "__parse_all.gd", "_aitelier_preview_probe.gd"):
            continue
        if p.is_file():
            h.update(rel.encode())
            h.update(b"\x00")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()

def resident(proj, argv):
    cfg = load_cfg()
    version = cfg.get("version", "4.7.2.stable")
    gen = int(os.environ.get("AITELIER_DEV_PREVIEW_GENERATION", "0"))
    cdir = Path(os.environ.get("AITELIER_DEV_PREVIEW_CONTROL_DIR", ""))
    cdir.mkdir(parents=True, exist_ok=True)
    marker = cfg.get("runtime_fail_marker", "runtime_fail.marker")
    if marker and (proj / marker).is_file():
        record("runtime_start_failed", {"marker": marker})
        sys.stderr.write("ERROR: simulated preview runtime start failure\n")
        sys.stderr.flush()
        return 1
    home = Path(os.environ["HOME"])
    userdir = home / ".local" / "share" / "godot" / "app_userdata" / "preview"
    userdir.mkdir(parents=True, exist_ok=True)
    (userdir / "save.json").write_text(json.dumps({"label": label(proj), "generation": gen}))
    sys.stdout.write("Godot Engine v%s (fake preview runtime)\n" % version)
    sys.stdout.write("DISPLAY=%s\nHOME=%s\nLABEL=%s\nPREVIEW_GENERATION=%d\n" % (
        os.environ.get("DISPLAY", ""), os.environ.get("HOME"), label(proj), gen))
    sys.stdout.flush()
    gl = cfg.get("gl_device", "llvmpipe")
    if gl:
        sys.stderr.write("Using Device: %s\n" % gl)
    sys.stderr.flush()
    record("resident", {"label": label(proj), "generation": gen,
                        "pid": os.getpid()})
    ready_fault = cfg.get("ready_fault")
    if ready_fault is None:
        (cdir / "ready.json").write_text(json.dumps(
            {"pid": os.getpid(), "generation": gen, "version": version}))
    elif ready_fault == "wrong_pid":
        (cdir / "ready.json").write_text(json.dumps(
            {"pid": os.getpid() + 1, "generation": gen, "version": version}))
    elif ready_fault == "wrong_generation":
        (cdir / "ready.json").write_text(json.dumps(
            {"pid": os.getpid(), "generation": gen + 1, "version": version}))
    elif ready_fault == "bad_json":
        (cdir / "ready.json").write_text("{not-json")
    elif ready_fault == "none":
        pass
    frames = 0
    seq = 0
    wait_sec = float(cfg.get("wait_frames_sec", 0.01))
    def reply(rid, payload, exit_after=False):
        p = cdir / (rid + ".reply.json")
        tmp = cdir / (rid + ".reply.json.tmp")
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, p)
        if exit_after:
            os._exit(0)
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
                reply(rid, {"ok": False, "reply_id": rid, "pid": os.getpid(),
                            "error": "generation mismatch", "generation": gen})
                try:
                    rp.unlink()
                except OSError:
                    pass
                continue
            record("request", {"reply_id": rid,
                               "actions": [a.get("type") for a in actions]})
            for a in actions:
                kind = a.get("type")
                if kind in ("mouse_move", "mouse_click", "key", "touch"):
                    inputs.append({k: a.get(k) for k in (
                        "type", "x", "y", "button", "key", "phase") if k in a})
                elif kind == "wait_frames":
                    total = max(1, int(a.get("frames", 1))) * wait_sec
                    end = time.monotonic() + min(total, 9.0)
                    while time.monotonic() < end:
                        time.sleep(0.01)
                elif kind == "look":
                    cp = a.get("capture_path")
                    if cp:
                        fault = cfg.get("reply_fault")
                        if fault == "bad_png_struct":
                            Path(cp).parent.mkdir(parents=True, exist_ok=True)
                            ihdr = struct.pack(">IIBBBBB", 1280, 720, 8, 2, 0, 0, 0)
                            bad = (b"\x89PNG\r\n\x1a\n" +
                                   struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr +
                                   struct.pack(">I", 0xdeadbeef))
                            Path(cp).write_bytes(bad)
                            captures.append({"path": cp, "width": 1280, "height": 720})
                        elif fault == "bad_png":
                            Path(cp).parent.mkdir(parents=True, exist_ok=True)
                            Path(cp).write_bytes(b"not-a-png-bytes")
                            captures.append({"path": cp, "width": 1280, "height": 720})
                        else:
                            seed = "%s|%d|%d|%d" % (label(proj), gen, seq, frames)
                            write_png(cp, 1280, 720, seed)
                            captures.append({"path": cp, "width": 1280, "height": 720})
                        seq += 1
            state = {"label": label(proj), "generation": gen, "frames": frames,
                     "inputs": inputs}
            blob = proj / "state_blob.txt"
            if blob.is_file():
                state["blob"] = blob.read_text(encoding="utf-8", errors="replace")
            payload = {"ok": True, "reply_id": rid, "pid": os.getpid(),
                       "generation": gen, "frames": frames, "inputs": inputs,
                       "captures": captures, "state": state}
            fault = cfg.get("reply_fault")
            if fault == "no_reply_id":
                payload.pop("reply_id", None)
            elif fault == "wrong_pid":
                payload["pid"] = os.getpid() + 10000
            elif fault == "generation_float":
                payload["generation"] = float(gen) + 0.9
            elif fault == "ok_string":
                payload["ok"] = "false"
            elif fault == "reply_id_number":
                payload["reply_id"] = 12345
            exit_after = fault == "exit_after_reply"
            if exit_after:
                # Parent exits first; a short-lived child delivers the reply
                # afterwards so the recorded runtime pid is provably gone.
                child = os.fork()
                if child == 0:
                    time.sleep(0.05)
                    p = cdir / (rid + ".reply.json")
                    tmp = cdir / (rid + ".reply.json.tmp")
                    tmp.write_text(json.dumps(payload))
                    os.replace(tmp, p)
                    os._exit(0)
                os._exit(0)
            reply(rid, payload, exit_after=False)
            if not exit_after:
                try:
                    rp.unlink()
                except OSError:
                    pass
        time.sleep(0.02)

def main():
    argv = sys.argv[1:]
    cfg = load_cfg()
    if "--version" in argv:
        record("version")
        print(cfg.get("version", "4.7.2.stable"))
        return 0
    proj = project_from_argv(argv)
    if "--script" in argv and any(a.startswith("res://") and "parse_all" in a for a in argv):
        existing = None
        try:
            existing = (proj / "__parse_all.gd").read_text(encoding="utf-8")
        except Exception:
            existing = None
        pg_text = ""
        try:
            pg_text = (proj / "project.godot").read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        record("reparse", {"project": str(proj), "existing_parse_all": existing,
                           "probe_file": (proj / "_aitelier_preview_probe.gd").is_file(),
                           "probe_autoload": "_aitelier_preview_probe.gd" in pg_text})
        errs = []
        if proj is not None:
            errs = scan_broken(proj, skip_preload_only=False)
            emit_parse_errors(errs)
        fault = cfg.get("reparse_fault")
        if fault == "killed":
            os.kill(os.getpid(), signal.SIGKILL)
        if fault == "no_marker":
            return 0
        if fault == "exit_1":
            return 1
        if proj is not None:
            all_gd = [p for p in proj.rglob("*.gd")
                      if ".godot" not in p.parts and
                      not p.name.startswith("__aitelier_parse_all_")]
        else:
            all_gd = []
        loaded = max(0, len(all_gd) - len(errs))
        sys.stdout.write("PARSE_ALL_LOADED=%d/%d\n" % (loaded, len(all_gd)))
        sys.stdout.flush()
        return 0
    if "--import" in argv:
        pre_godot = {}
        if proj is not None and (proj / ".godot").is_dir():
            for p in sorted((proj / ".godot").rglob("*")):
                if p.is_file():
                    try:
                        pre_godot[p.relative_to(proj / ".godot").as_posix()] = \
                            p.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        pass
        pg_text = ""
        if proj is not None:
            try:
                pg_text = (proj / "project.godot").read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                pass
        try:
            seen_now = json.loads(STATE_PATH.read_text())
        except Exception:
            seen_now = {}
        would_noise = bool(cfg.get("cold_parse_noise")) and \
            str(proj) not in seen_now
        record("import", {"project": str(proj), "pre_godot": pre_godot,
                          "probe_file": proj is not None and
                          (proj / "_aitelier_preview_probe.gd").is_file(),
                          "probe_autoload": "_aitelier_preview_probe.gd" in pg_text,
                          "cold_noise": would_noise})
        delay = float(cfg.get("import_delay_sec", 0.0) or 0.0)
        delay_sub = cfg.get("import_delay_path_contains")
        if delay > 0 and (not delay_sub or delay_sub in str(proj)):
            time.sleep(delay)
        if proj is None or not (proj / "project.godot").is_file():
            sys.stderr.write("ERROR: project.godot not found\n")
            return 1
        fail_sub = cfg.get("fail_import_path_contains")
        if fail_sub and fail_sub in str(proj):
            sys.stderr.write("ERROR: simulated candidate import failure\n")
            return 1
        if cfg.get("cold_parse_noise"):
            try:
                seen = json.loads(STATE_PATH.read_text())
            except Exception:
                seen = {}
            key = str(proj)
            if key not in seen:
                seen[key] = True
                STATE_PATH.write_text(json.dumps(seen))
                sys.stderr.write("SCRIPT ERROR: Parse Error: cold phantom\n")
                sys.stderr.write("          at: GDScript::reload (res://cold_phantom.gd:1)\n")
        errs = scan_broken(proj, skip_preload_only=True)
        if errs:
            emit_parse_errors(errs)
            return 1
        gd = proj / ".godot"
        gd.mkdir(exist_ok=True)
        (gd / "imported").write_text("fake-import")
        (gd / "assets.sha").write_text(assets_digest(proj))
        return 0
    if "--export-release" in argv or "--export-debug" in argv:
        flag = "--export-release" if "--export-release" in argv else "--export-debug"
        idx = argv.index(flag)
        out = Path(argv[idx + 2])
        start_delay = float(cfg.get("web_export_start_delay_sec", 0.0) or 0.0)
        if start_delay > 0:
            time.sleep(start_delay)
        record("web_export_start", {"pid": os.getpid(), "output": str(out),
                                    "project": str(proj)})
        delay = float(cfg.get("web_export_delay_sec", 0.0))
        if delay > 0:
            time.sleep(delay)
        templates = Path(os.environ.get("HOME", "")) / ".local" / "share" / "godot" / "export_templates"
        visible = templates.is_dir() and any(p.is_file() for p in templates.rglob("*"))
        if not visible:
            record("web_export_failed", {"reason": "no templates",
                                         "templates": str(templates)})
            sys.stderr.write("ERROR: No export templates found for Web\n")
            return 1
        record("web_export", {"output": str(out), "project": str(proj),
                              "templates": str(templates), "templates_visible": True})
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("<!doctype html><title>fake preview export</title>")
        (out.parent / "index.wasm").write_bytes(b"fake-wasm")
        return 0
    if proj is not None:
        return resident(proj, argv)
    sys.stderr.write("fake godot: unsupported invocation\n")
    return 2

if __name__ == "__main__":
    sys.exit(main())
"""

FAKE_XVFB = r"""#!/usr/bin/env python3
import json, os, signal, socket, sys, time
from pathlib import Path
REC = @XVFB_RECORD@
display = sys.argv[1] if len(sys.argv) > 1 else ":99"
n = display.lstrip(":")
sockdir = Path("/tmp/.X11-unix")
sockdir.mkdir(parents=True, exist_ok=True)
sock_path = sockdir / f"X{n}"
lock_path = Path(f"/tmp/.X{n}-lock")
stop = False
def _stop(_signum, _frame):
    global stop
    stop = True
signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
try:
    try:
        if sock_path.exists() or sock_path.is_symlink():
            sock_path.unlink()
        if lock_path.exists() or lock_path.is_symlink():
            lock_path.unlink()
    except OSError:
        pass
    sock.bind(str(sock_path))
    sock.listen(1)
    lock_path.write_text(str(os.getpid()))
except OSError:
    try:
        sock.close()
    except OSError:
        pass
    sys.exit(1)
with open(REC, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid(),
                         "env_keys": sorted(os.environ.keys())}) + "\n")
try:
    while not stop:
        time.sleep(0.03)
finally:
    try:
        sock.close()
    except OSError:
        pass
    for p in (sock_path, lock_path):
        try:
            p.unlink()
        except OSError:
            pass
"""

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


def wait_until(pred, timeout: float = 10.0, interval: float = 0.03):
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
    record = root / "godot.jsonl"
    xvfb_record = root / "xvfb.jsonl"
    fake_config = root / "fake-config.json"
    fake_state = root / "fake-state.json"
    default_cfg = {
        "record": str(record), "version": "4.7.2.stable",
        "wait_frames_sec": 0.01, "gl_device": "llvmpipe",
        "cold_parse_noise": False, "fail_import_path_contains": None,
        "reply_fault": None, "runtime_fail_marker": "runtime_fail.marker",
        "web_export_delay_sec": 0.0, "web_export_start_delay_sec": 0.0,
        "reparse_fault": None, "import_delay_sec": 0.0,
        "import_delay_path_contains": None,
        "ready_fault": None,
    }
    fake_config.write_text(json.dumps(default_cfg))
    fake_godot = bin_dir / "fake-godot"
    fake_godot.write_text(
        FAKE_GODOT.replace("@CONFIG@", repr(str(fake_config)))
                  .replace("@FAKE_STATE@", repr(str(fake_state))),
        encoding="utf-8")
    fake_godot.chmod(0o755)
    fake_xvfb = bin_dir / "fake-xvfb"
    fake_xvfb.write_text(
        FAKE_XVFB.replace("@XVFB_RECORD@", repr(str(xvfb_record))),
        encoding="utf-8")
    fake_xvfb.chmod(0o755)
    templates = root / "export-templates"
    templates.mkdir()
    (templates / "version.txt").write_text("4.7.2.stable")
    (templates / "web_release.zip").write_bytes(b"fake-template")
    empty_dri = root / "empty-dri"
    empty_dri.mkdir()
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
        "AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR": str(templates),
        "AITELIER_TEST_SECRET_TOKEN": "worker-secret-do-not-leak",
        "AITELIER_PREVIEW_SLOTS": "1",
        "AITELIER_PREVIEW_LEASE_SEC": "20",
        "AITELIER_PREVIEW_HEARTBEAT_SEC": "0.2",
        "AITELIER_PREVIEW_QUEUE_MAX": "4",
        "AITELIER_PREVIEW_QUEUE_WAIT_SEC": "5",
        "AITELIER_DEV_PREVIEW_SLOT_POLL_SEC": "0.02",
        "AITELIER_DEV_PREVIEW_FORMAL_POLL_SEC": "0.05",
        "AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC": "10",
        "AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC": "10",
        "AITELIER_DEV_PREVIEW_START_WAIT_SEC": "5",
        "AITELIER_DEV_PREVIEW_DISPLAY_READY_SEC": "2",
        "AITELIER_DEV_PREVIEW_STOP_WAIT_SEC": "2",
        "AITELIER_DEV_PREVIEW_LOG_TAIL_BYTES": "4096",
    }
    h = {
        "root": root, "authorized": authorized, "state": state, "formal": formal,
        "owners_db": owners_db, "lock": lock, "env": env, "record": record,
        "xvfb_record": xvfb_record, "user_home": user_home, "sentinel": sentinel,
        "aitelier_home": aitelier_home, "fake_godot": fake_godot,
        "fake_xvfb": fake_xvfb, "sessions": [], "fake_config": fake_config,
        "fake_state": fake_state, "templates": templates, "empty_dri": empty_dri,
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


def set_fake_config(harness, **updates) -> dict:
    cfg = json.loads(harness["fake_config"].read_text())
    cfg.update(updates)
    harness["fake_config"].write_text(json.dumps(cfg))
    return cfg


def cli(harness, *args: str, env_override: dict | None = None,
        timeout: float = 30.0) -> subprocess.CompletedProcess:
    env = dict(harness["env"])
    if env_override:
        for key, value in env_override.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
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


def fake_assets_digest(proj: Path) -> str:
    """Mirror FAKE_GODOT.assets_digest for import-refresh assertions."""
    h = hashlib.sha256()
    for p in sorted(proj.rglob("*")):
        rel = p.relative_to(proj).as_posix()
        if ".godot" in p.parts or ".git" in p.parts or p.name in (
                "__parse_all.gd", "_aitelier_preview_probe.gd"):
            continue
        if p.is_file():
            h.update(rel.encode())
            h.update(b"\x00")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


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
    # Minimal allowlisted runtime env: no inherited worker secrets/arbitrary env.
    assert renv["AITELIER_TEST_SECRET_TOKEN"] is None
    assert "AITELIER_TEST_SECRET_TOKEN" not in resident[-1]["env_keys"]
    allowed_prefixes = ("PATH", "LC_ALL", "LANG", "HOME", "XDG_", "TMPDIR",
                        "LIBGL_ALWAYS_SOFTWARE", "GODOT_RENDER_BACKEND", "DISPLAY",
                        "AITELIER_DEV_PREVIEW_CONTROL_DIR",
                        "AITELIER_DEV_PREVIEW_GENERATION")
    for key in resident[-1]["env_keys"]:
        assert key.startswith(allowed_prefixes), key
    # Every engine invocation (version/import/compile/runtime/reparse) gets a
    # minimal allowlisted env, never inherited worker env or tokens.
    for rec in record_lines(harness):
        assert "AITELIER_TEST_SECRET_TOKEN" not in rec["env_keys"], rec["kind"]
        for key in rec["env_keys"]:
            assert key.startswith(allowed_prefixes), (rec["kind"], key)
    # Xvfb display helper was launched for windowed CPU runtime with minimal env.
    assert record_lines(harness, "xvfb"), "Xvfb helper not launched"
    xvfb_keys = record_lines(harness, "xvfb")[-1]["env_keys"]
    assert "AITELIER_TEST_SECRET_TOKEN" not in xvfb_keys
    for key in xvfb_keys:
        assert key.startswith(allowed_prefixes), key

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
    assert res["worker"]["worker_id"] == "worker-1"
    assert res["worker"]["resident"] is False
    assert res["worker"]["scope"] == "cli-invocation"
    assert res["worker"]["alive_observed"] is True
    assert res["render_backend"]["device"] is None
    assert res["render_backend"]["gl_device"] == "not_observed"
    assert res["sessions"][0]["runtime_live"] is True
    assert res["sessions"][0]["watcher_live"] is True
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
        log_path = sdir / "logs" / f"{e['stream']}.log"
        assert e["path"] == str(log_path)
        raw = log_path.read_bytes()
        assert e["bytes"] == len(raw) > 0
        assert e["sha256"] == hashlib.sha256(raw).hexdigest()
        assert e["tail_sha256"] == hashlib.sha256(
            e["tail"].encode("utf-8")).hexdigest()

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
             env_override={"AITELIER_DEV_PREVIEW_RENDER_BACKEND": "gpu",
                           "GODOT_DRI_DIR": str(harness["empty_dri"])})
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

    def imports_on_run_stage():
        return [r for r in record_lines(harness) if r["kind"] == "import" and
                "/run/" in r.get("project", "")]

    base_imports = len(imports_on_source())
    assert base_imports >= 1
    base_run = len(imports_on_run_stage())
    # label-only edit reuses the sealed cache AND refreshes import on candidate.
    (repo / "label.txt").write_text("c2")
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["source"]["generation"] == 2
    assert rel["result"]["cache"]["reused"] is True
    assert rel["result"]["cache"]["fresh_import"] is False
    assert rel["result"]["cache"]["import_ran"] is True
    assert rel["result"]["cache"]["identity_mismatch"] is False
    assert len(imports_on_source()) == base_imports
    assert len(imports_on_run_stage()) == base_run + 1

    # project.godot change + explicit requested reuse mismatch -> zero-effect
    # refusal (no copy/import/cache/process/generation change).
    old_key = cache1["cache_key"]
    source_project_before = (sd / "source" / "project.godot").read_bytes()
    manifest_before = (sd / "manifest.json").read_bytes()
    ident_before = (sd / "cache" / "identity.json").read_bytes()
    pid_before = read_state(harness, sid)["runtime"]["pid"]
    pg = repo / "project.godot"
    pg.write_text(pg.read_text() + "\n; config change\n")
    cp = cli(harness, "reload", sid, "--reuse-cache")
    mm = parse_single(cp)
    assert cp.returncode != 0 and mm["ok"] is False
    assert mm["status"] == "refused"
    assert mm["refusal"]["code"] == "cache_identity_mismatch"
    assert mm["refusal"]["blocked_by"] == "cache_identity_mismatch"
    assert read_state(harness, sid)["generation"] == 2
    assert read_state(harness, sid)["runtime"]["pid"] == pid_before
    assert pid_alive(pid_before)
    assert (sd / "source" / "project.godot").read_bytes() == source_project_before
    assert (sd / "manifest.json").read_bytes() == manifest_before
    assert (sd / "cache" / "identity.json").read_bytes() == ident_before
    assert len(imports_on_source()) == base_imports
    assert len(imports_on_run_stage()) == base_run + 1

    # Same change without explicit reuse: replace own cache + fresh import.
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True and rel["source"]["generation"] == 3
    cache = rel["result"]["cache"]
    assert cache["reused"] is False and cache["fresh_import"] is True
    assert cache["identity_mismatch"] is False
    assert cache["code"] is None
    assert cache["cache_key"] != old_key
    assert "cache_identity_mismatch" not in rel.get("warnings", [])
    assert len(imports_on_source()) == base_imports
    # Fresh-cache path runs cold diagnostic + authoritative import + reparse
    # on the single candidate tree, so two imports land on /run/proj.
    assert len(imports_on_run_stage()) == base_run + 3
    ident2 = json.loads((sd / "cache" / "identity.json").read_text())
    assert ident2["cache_key"] == cache["cache_key"]
    assert ident2["project_config_sha256"] != ident["project_config_sha256"]

    # Engine version change + explicit reuse mismatch -> zero-effect refusal.
    set_fake_config(harness, version="4.9.0.stable")
    state_before = read_state(harness, sid)
    pid_before = state_before["runtime"]["pid"]
    cache_before = (sd / "cache" / "identity.json").read_bytes()
    source_before = (sd / "source" / "project.godot").read_bytes()
    cp = cli(harness, "reload", sid, "--reuse-cache")
    em = parse_single(cp)
    assert cp.returncode != 0 and em["ok"] is False and em["status"] == "refused"
    assert em["refusal"]["code"] == "cache_identity_mismatch"
    assert em["refusal"]["blocked_by"] == "cache_identity_mismatch"
    st_after = read_state(harness, sid)
    assert st_after["generation"] == 3
    assert st_after["runtime"]["pid"] == pid_before and pid_alive(pid_before)
    assert (sd / "cache" / "identity.json").read_bytes() == cache_before
    assert (sd / "source" / "project.godot").read_bytes() == source_before
    assert len(imports_on_source()) == base_imports
    assert len(imports_on_run_stage()) == base_run + 3

    # Without explicit reuse: fresh import replaces cache and restarts runtime.
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True
    assert rel["source"]["generation"] == 3
    assert rel["runtime"]["verified"] is True
    cache = rel["result"]["cache"]
    assert cache["reused"] is False and cache["fresh_import"] is True
    assert cache["identity_mismatch"] is False and cache["code"] is None
    assert cache["engine_version"] == "4.9.0.stable"
    assert cache["cache_key"] != ident2["cache_key"]
    assert len(imports_on_run_stage()) == base_run + 5
    assert rel["result"]["restarted"] is True
    ident3 = json.loads((sd / "cache" / "identity.json").read_text())
    assert ident3["cache_key"] == cache["cache_key"]

    # Requested reuse with matching identity succeeds and reuses (no restart).
    cp = cli(harness, "reload", sid, "--reuse-cache")
    rel = parse_single(cp)
    assert cp.returncode == 0
    assert rel["result"]["changed"] is False
    assert rel["result"]["restarted"] is False
    assert rel["source"]["generation"] == 3
    assert (rel["result"]["cache"] or {}).get("reused") is True
    assert rel["result"]["cache"]["identity_mismatch"] is False
    assert len(imports_on_run_stage()) == base_run + 5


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
    env2 = {"AITELIER_PREVIEW_SLOTS": "2",
            "AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC": "30"}
    slow = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 400}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env2}, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    slow2 = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 400}])],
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
            "AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC": "30"}
    holder = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 600}])],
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
             "AITELIER_PREVIEW_QUEUE_WAIT_SEC": "10",
             # Frozen holders must not be SIGSTOPped mid-heartbeat transaction.
             "AITELIER_PREVIEW_HEARTBEAT_SEC": "30",
             "AITELIER_PREVIEW_LEASE_SEC": "60"}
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
        req_before = len([r for r in record_lines(harness)
                          if r["kind"] == "request"])
        holder = spawn("play", sid, "--actions",
                       json.dumps([{"type": "wait_frames", "frames": 80}]), env=env)
        # Wait until it truly owns the slot and is inside the request (fence and
        # acquisition transaction definitely released before SIGSTOP).
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness))
                   and len([r for r in record_lines(harness)
                            if r["kind"] == "request"]) > req_before)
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
                        env={**env_q, "AITELIER_PREVIEW_QUEUE_MAX": "4",
                             "AITELIER_DEV_PREVIEW_SLOT_POLL_SEC": "1.5"})
        wait_until(lambda: len(read_queue(harness)) == 1)
        time.sleep(0.15)
        # Freeze only after proving it is not inside the fence critical section.
        fence_fd = os.open(str(harness["state"] / "preview-slots.lock"),
                           os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fence_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.kill(waiter1.pid, signal.SIGSTOP)  # frozen queued waiter, row remains
            fcntl.flock(fence_fd, fcntl.LOCK_UN)
        finally:
            os.close(fence_fd)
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
        dead = spawn("look", sid, "--timeout", "2", env=env_one)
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
        new_waiter = spawn("look", sid, "--timeout", "20", env=env_one)
        wait_until(lambda: len(read_queue(harness)) == 1 and
                   read_queue(harness)[0]["waiter_id"] != stale["waiter_id"],
                   timeout=10)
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
        expired_waiter = spawn("look", sid, "--timeout", "4", env=slow_env)
        wait_until(lambda: len(read_queue(harness)) == 1)
        oute, erre = expired_waiter.communicate(timeout=15)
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

    # Heartbeat renews a short lease past its nominal expiry while active.
    # Keep enough lease/play margin that a loaded host scheduling stall does
    # not legitimately expire the lease or finish the play before assertions.
    env_hb = {"AITELIER_PREVIEW_LEASE_SEC": "8.0",
              "AITELIER_PREVIEW_HEARTBEAT_SEC": "0.2",
              "AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC": "30"}
    slow = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 600},
                     {"type": "wait_frames", "frames": 600}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env_hb},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness)))
        first = [r for r in read_slots(harness) if r["status"] == "active"][0]
        lease_wait = max(0.0, first["lease_expires_at"] - time.time()) + 0.3
        time.sleep(lease_wait)  # longer than nominal 8.0s lease
        row = [r for r in read_slots(harness) if r["status"] == "active"][0]
        assert row["lease_expires_at"] > first["lease_expires_at"]
        assert row["heartbeat_at"] > first["heartbeat_at"]
        cp = cli(harness, "look", sid, "--timeout", "0", env_override=env_hb)
        busy = parse_single(cp)
        assert cp.returncode != 0 and busy["refusal"]["code"] == "slot_busy"
        assert all(r["status"] != "owner_lost" for r in read_slots(harness))
    finally:
        slow.communicate(timeout=30)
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
    raw_stdout = stdout_log.read_bytes()
    assert entries[0]["bytes"] == len(raw_stdout)
    assert entries[0]["sha256"] == hashlib.sha256(raw_stdout).hexdigest()
    assert entries[0]["tail_sha256"] == hashlib.sha256(
        entries[0]["tail"].encode("utf-8")).hexdigest()
    cp = cli(harness, "logs", sid, "--stream", "stderr", "--tail", "999999")
    logs = parse_single(cp)
    assert logs["result"]["tail_bytes"] == 4096
    e = logs["evidence"]["logs"][0]
    assert e["stream"] == "stderr" and "STDERR_MARKER" in e["tail"]
    assert len(e["tail"].encode("utf-8")) <= 4096
    assert "TAIL_MARKER" not in e["tail"]
    raw_stderr = stderr_log.read_bytes()
    assert e["sha256"] == hashlib.sha256(raw_stderr).hexdigest()
    assert e["tail_sha256"] == hashlib.sha256(e["tail"].encode("utf-8")).hexdigest()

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
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_OWNER", "owner-a")
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_WORKER_ID", "worker-1")
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_PROJECT", "project-a")
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_ATTEMPT", "attempt-a")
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
        "stopped": True, "residual_processes": [], "residual_records": [],
        "residual_groups": [], "killed": False}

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


# ── 13. required verified identity env ──────────────────────────────────────
def test_identity_env_missing_refuses_zero_effect(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "identity"})
    # Missing any one of the four verified identity values refuses start with
    # zero side effects (no state root/session/ledger created).
    for key in ("AITELIER_DEV_PREVIEW_OWNER", "AITELIER_DEV_PREVIEW_WORKER_ID",
                "AITELIER_DEV_PREVIEW_ATTEMPT", "AITELIER_DEV_PREVIEW_PROJECT"):
        cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
                 "--worktree", str(repo), env_override={key: None})
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False and env["status"] == "refused"
        assert env["refusal"]["blocked_by"] == "not_authorized"
        assert env["refusal"]["code"] == "not_authorized"
        assert not harness["state"].exists()
        assert record_lines(harness) == []
    cp = cli(harness, "health", env_override={"AITELIER_DEV_PREVIEW_OWNER": ""})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "not_authorized"
    assert not harness["state"].exists()

    sid, _ = start_session(harness, repo)
    before_state = tree_snapshot(harness["state"])
    before_records = len(record_lines(harness))
    before_slots = read_slots(harness)
    for key in ("AITELIER_DEV_PREVIEW_OWNER", "AITELIER_DEV_PREVIEW_WORKER_ID",
                "AITELIER_DEV_PREVIEW_ATTEMPT", "AITELIER_DEV_PREVIEW_PROJECT"):
        for cmd in (("look", sid), ("logs", sid), ("stop", sid), ("reload", sid),
                    ("health", "--session", sid)):
            cp = cli(harness, *cmd, env_override={key: None})
            env = parse_single(cp)
            assert cp.returncode != 0 and env["ok"] is False
            assert env["refusal"]["blocked_by"] == "not_authorized"
    assert tree_snapshot(harness["state"]) == before_state
    assert len(record_lines(harness)) == before_records
    assert read_slots(harness) == before_slots


# ── 14. compile explicit reparse + cold diagnostic non-gating ───────────────
def test_compile_explicit_reparse_and_cold_noise_non_gating(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "compile"})
    sid, _ = start_session(harness, repo)
    # Cold import noise is diagnostic only; clean warm import + reparse pass.
    set_fake_config(harness, cold_parse_noise=True)
    cp = cli(harness, "check", sid)
    clean = parse_single(cp)
    assert cp.returncode == 0 and clean["ok"] is True
    assert clean["result"]["compile_ok"] is True
    assert clean["result"]["errors"] == []
    phases = clean["result"]["phases"]
    assert phases["cold_import"]["diagnostic_errors_ignored"] >= 1
    assert phases["warm_import"]["returncode"] == 0
    assert any(r["kind"] == "reparse" for r in record_lines(harness))

    # Preload-only syntax error passes imports (fake import skips preload-only)
    # and is caught only by the explicit --script res://__parse_all.gd pass.
    set_fake_config(harness, cold_parse_noise=False)
    (repo / "preload_only.gd").write_text(
        "# preload-only\nvar ok := 1\nvar broken = BROKEN_SYNTAX\n")
    rec_before = len(record_lines(harness))
    cp = cli(harness, "check", sid)
    bad = parse_single(cp)
    assert cp.returncode != 0 and bad["ok"] is False and bad["status"] == "failed"
    assert bad["refusal"]["code"] == "compile_failed"
    assert bad["result"]["compile_ok"] is False
    assert bad["result"]["phases"]["warm_import"]["returncode"] == 0
    errs = bad["result"]["errors"]
    assert any(e["kind"] == "parse" and e["file"] == "res://preload_only.gd" and
               e["line"] == 3 for e in errs), errs
    new_recs = record_lines(harness)[rec_before:]
    assert any(r["kind"] == "import" for r in new_recs)
    assert any(r["kind"] == "reparse" for r in new_recs)
    (repo / "preload_only.gd").write_text("# preload-only\nvar ok := 1\n")
    cp = cli(harness, "check", sid)
    fixed = parse_single(cp)
    assert cp.returncode == 0 and fixed["result"]["compile_ok"] is True
    assert fixed["result"]["errors"] == []


def _headless_records(recs):
    return [r for r in recs if r["kind"] in ("import", "reparse")]


def _godot_tree_digests(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def test_reload_reuse_single_candidate_tree_two_headless_calls(harness):
    repo = make_repo(harness["authorized"], "game", {
        "label.txt": "one", "assets/hero.bin": b"asset-1"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_digest = fake_assets_digest(sd / "source")
    assert (sd / "source" / ".godot" / "assets.sha").read_text() == old_digest
    rec_before = len(record_lines(harness))
    # Benign visual/asset edit with unchanged project.godot -> cache reuse.
    (repo / "label.txt").write_text("two")
    (repo / "assets" / "hero.bin").write_bytes(b"asset-2")
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True, rel.get("refusal")
    assert rel["source"]["generation"] == 2
    cache = rel["result"]["cache"]
    assert cache["reused"] is True and cache["fresh_import"] is False
    assert cache["import_ran"] is True
    assert cache["requested_reuse"] is False
    assert cache["identity_mismatch"] is False and cache["code"] is None
    headless = _headless_records(record_lines(harness)[rec_before:])
    # Exactly two headless invocations: authoritative gating import + reparse.
    assert [r["kind"] for r in headless] == ["import", "reparse"], headless
    paths = [r["project"] for r in headless]
    assert all("/run/proj" in p for p in paths), paths
    assert all("/raw/" not in p for p in paths), paths
    assert paths[0] == paths[1], paths
    imp, rep = headless
    # Probe installed in the candidate tree before both gating phases.
    assert imp["probe_file"] is True and imp["probe_autoload"] is True
    assert rep["probe_file"] is True and rep["probe_autoload"] is True
    # Old sealed session cache was copied into candidate .godot BEFORE import.
    assert imp["pre_godot"].get("imported") == "fake-import"
    assert imp["pre_godot"].get("assets.sha") == old_digest
    # Candidate import refreshed the asset digest on that same tree; cache_new
    # and the committed source/.godot derive from the same tree.
    new_digest = fake_assets_digest(sd / "source")
    assert new_digest != old_digest
    assert (sd / "source" / ".godot" / "assets.sha").read_text() == new_digest
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_text() == new_digest
    assert _godot_tree_digests(sd / "source" / ".godot") == \
        _godot_tree_digests(sd / "cache" / "godot_cache")


def test_reload_fresh_cache_three_calls_cold_noise_non_gating(harness):
    repo = make_repo(harness["authorized"], "game", {
        "label.txt": "fresh-1", "assets/hero.bin": b"asset-1"})
    sid, env1 = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_key = env1["result"]["cache"]["cache_key"]
    old_digest = fake_assets_digest(sd / "source")
    set_fake_config(harness, cold_parse_noise=True)
    rec_before = len(record_lines(harness))
    # project.godot change forces a fresh cache identity (no reuse).
    pg = repo / "project.godot"
    pg.write_text(pg.read_text() + "\n; fresh cache\n")
    (repo / "assets" / "hero.bin").write_bytes(b"asset-2")
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True, rel.get("refusal")
    assert rel["source"]["generation"] == 2
    cache = rel["result"]["cache"]
    assert cache["reused"] is False and cache["fresh_import"] is True
    assert cache["import_ran"] is True
    assert cache["identity_mismatch"] is False and cache["code"] is None
    assert cache["cache_key"] != old_key
    headless = _headless_records(record_lines(harness)[rec_before:])
    # Fresh-cache path: cold diagnostic + authoritative import + reparse on the
    # same candidate tree (three headless calls, no fourth import).
    assert [r["kind"] for r in headless] == ["import", "import", "reparse"], headless
    paths = [r["project"] for r in headless]
    assert all("/run/proj" in p for p in paths), paths
    assert all("/raw/" not in p for p in paths), paths
    assert len(set(paths)) == 1, paths
    cold, warm, rep = headless
    # Cold diagnostic phantom parse noise is emitted and does not gate.
    assert cold["cold_noise"] is True and warm["cold_noise"] is False
    assert all(r["probe_file"] is True and r["probe_autoload"] is True
               for r in headless)
    # Identity changed: old sealed cache was NOT copied before cold import.
    assert cold["pre_godot"] == {}
    assert warm["pre_godot"].get("imported") == "fake-import"
    new_digest = fake_assets_digest(sd / "source")
    assert new_digest != old_digest
    assert (sd / "source" / ".godot" / "assets.sha").read_text() == new_digest
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_text() == new_digest
    assert _godot_tree_digests(sd / "source" / ".godot") == \
        _godot_tree_digests(sd / "cache" / "godot_cache")
    ident = json.loads((sd / "cache" / "identity.json").read_text())
    assert ident["cache_key"] == cache["cache_key"]


def test_reload_reparse_and_import_gates_preserve_old_generation(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "v1"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    st0 = read_state(harness, sid)
    pid0 = st0["runtime"]["pid"]
    manifest0 = (sd / "manifest.json").read_bytes()
    ident0 = (sd / "cache" / "identity.json").read_bytes()
    assets0 = (sd / "cache" / "godot_cache" / "assets.sha").read_bytes()
    # Preload-only syntax error passes --import but gates via explicit reparse.
    (repo / "preload_only.gd").write_text(
        "# preload-only\nvar ok := 1\nvar broken = BROKEN_SYNTAX\n")
    cp = cli(harness, "reload", sid)
    bad = parse_single(cp)
    assert cp.returncode != 0 and bad["ok"] is False
    assert bad["refusal"]["code"] == "compile_failed"
    assert bad["refusal"]["blocked_by"] == "compile_failed"
    assert bad["result"]["generation"] == 1
    assert bad["result"]["previous_generation_preserved"] is True
    assert bad["result"]["phases"]["warm_import"]["returncode"] == 0
    assert any(e["kind"] == "parse" and e["file"] == "res://preload_only.gd" and
               e["line"] == 3 for e in bad["result"]["errors"]), bad["result"]
    assert "res://preload_only.gd" in bad["refusal"]["detail"]
    assert read_state(harness, sid)["generation"] == 1 and pid_alive(pid0)
    assert (sd / "source" / "label.txt").read_text() == "v1"
    assert not (sd / "source" / "preload_only.gd").exists()
    assert (sd / "manifest.json").read_bytes() == manifest0
    assert (sd / "cache" / "identity.json").read_bytes() == ident0
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_bytes() == assets0
    (repo / "preload_only.gd").unlink()
    # Reparse faults carry the existing execution-error compile refusal shape.
    for fault in ("no_marker", "exit_1", "killed"):
        set_fake_config(harness, reparse_fault=fault)
        (repo / "label.txt").write_text("bad-" + fault)
        cp = cli(harness, "reload", sid)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False, fault
        assert env["refusal"]["code"] == "compile_failed", fault
        assert env["refusal"]["blocked_by"] == "compile_failed", fault
        assert env["result"]["generation"] == 1, fault
        assert env["result"]["previous_generation_preserved"] is True, fault
        errs = env["result"]["errors"]
        assert any(e.get("kind") == "execution" for e in errs), (fault, errs)
        assert "reparse" in " ".join(
            e.get("msg", "") for e in errs).lower(), (fault, errs)
        assert read_state(harness, sid)["generation"] == 1, fault
        assert pid_alive(pid0), fault
        assert (sd / "source" / "label.txt").read_text() == "v1", fault
        assert (sd / "manifest.json").read_bytes() == manifest0, fault
        assert (sd / "cache" / "identity.json").read_bytes() == ident0, fault
    set_fake_config(harness, reparse_fault=None)
    # Pure import failure on the candidate run tree stays import_failed with
    # source_boundary and zero effect on the committed generation.
    set_fake_config(harness, fail_import_path_contains="/run/proj")
    (repo / "label.txt").write_text("import-fail")
    cp = cli(harness, "reload", sid)
    imp = parse_single(cp)
    assert cp.returncode != 0 and imp["ok"] is False
    assert imp["refusal"]["code"] == "import_failed"
    assert imp["refusal"]["blocked_by"] == "source_boundary"
    assert imp["result"]["generation"] == 1
    assert imp["result"]["previous_generation_preserved"] is True
    assert read_state(harness, sid)["generation"] == 1 and pid_alive(pid0)
    assert (sd / "source" / "label.txt").read_text() == "v1"
    assert (sd / "manifest.json").read_bytes() == manifest0
    assert (sd / "cache" / "identity.json").read_bytes() == ident0
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_bytes() == assets0


# ── 15. transactional reload rollback on import and restart failure ──────────
def test_reload_transactional_import_and_start_failure(harness):
    repo = make_repo(harness["authorized"], "game", {
        "label.txt": "v1", "keep.txt": "keep"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)

    def source_files():
        root = sd / "source"
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file() and ".godot" not in p.parts}

    src0 = source_files()
    manifest0 = (sd / "manifest.json").read_bytes()
    cache_ident0 = (sd / "cache" / "identity.json").read_bytes()
    cache_assets0 = (sd / "cache" / "godot_cache" / "assets.sha").read_bytes()
    state0 = read_state(harness, sid)
    pid0 = state0["runtime"]["pid"]
    pids0 = [p["pid"] for p in state0["runtime"]["processes"]]
    assert pid_alive(pid0) and len(pids0) == 3

    # Import failure in candidate staging: old source/generation/runtime intact.
    set_fake_config(harness, fail_import_path_contains="/run/proj")
    (repo / "label.txt").write_text("v2")
    (repo / "new_stale.txt").write_text("must not appear under old generation")
    cp = cli(harness, "reload", sid)
    imp = parse_single(cp)
    assert cp.returncode != 0 and imp["ok"] is False
    assert imp["refusal"]["blocked_by"] == "source_boundary"
    assert imp["result"]["generation"] == 1
    assert imp["result"]["previous_generation_preserved"] is True
    assert read_state(harness, sid)["generation"] == 1
    assert source_files() == src0
    assert not (sd / "source" / "new_stale.txt").exists()
    assert (sd / "manifest.json").read_bytes() == manifest0
    assert (sd / "cache" / "identity.json").read_bytes() == cache_ident0
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_bytes() == cache_assets0
    assert pid_alive(pid0)
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "running" and st["runtime"]["pid"] == pid0

    # Restart failure after old runtime stopped + candidate applied: full
    # rollback of source/cache/manifest/generation; runtime recorded truthfully.
    set_fake_config(harness, fail_import_path_contains=None,
                    runtime_fail_marker="runtime_fail.marker")
    (repo / "runtime_fail.marker").write_text("fail new generation start")
    (repo / "label.txt").write_text("v3")
    cp = cli(harness, "reload", sid)
    start_fail = parse_single(cp)
    assert cp.returncode != 0 and start_fail["ok"] is False
    assert start_fail["refusal"]["code"] == "runtime_start_failed"
    assert start_fail["result"]["generation"] == 1
    assert start_fail["result"]["previous_generation_preserved"] is True
    assert read_state(harness, sid)["generation"] == 1
    assert source_files() == src0
    assert not (sd / "source" / "runtime_fail.marker").exists()
    assert (sd / "source" / "label.txt").read_text() == "v1"
    assert (sd / "manifest.json").read_bytes() == manifest0
    assert (sd / "cache" / "identity.json").read_bytes() == cache_ident0
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_bytes() == cache_assets0
    state_after = read_state(harness, sid)
    assert state_after["runtime"]["state"] in ("failed", "stopped")
    assert state_after["runtime"].get("pid") is None
    assert not state_after["runtime"].get("residual_unconfirmed")
    assert not any(pid_alive(p) for p in pids0)

    # Recovery: fixing the source and reloading advances to generation 2.
    (repo / "runtime_fail.marker").unlink()
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True
    assert rel["source"]["generation"] == 2
    assert rel["result"]["changed"] is True
    assert (sd / "source" / "label.txt").read_text() == "v3"
    assert not (sd / "source" / "runtime_fail.marker").exists()
    cp = cli(harness, "look", sid)
    look = parse_single(cp)
    assert cp.returncode == 0 and look["evidence"]["state_snapshot"]["label"] == "v3"


# ── 16. cache asset refresh + parked restore cache identity ───────────────────
def test_cache_asset_refresh_and_parked_restore_identity(harness):
    repo = make_repo(harness["authorized"], "game", {
        "label.txt": "asset-v1", "assets/hero.bin": b"asset-1"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_digest = fake_assets_digest(sd / "source")
    assert (sd / "source" / ".godot" / "assets.sha").read_text() == old_digest

    def imports_on_run_stage():
        return [r for r in record_lines(harness) if r["kind"] == "import" and
                "/run/" in r.get("project", "")]

    def imports_on_source():
        return [r for r in record_lines(harness) if r["kind"] == "import" and
                r.get("project", "").startswith(str(sd / "source"))]

    run_before = len(imports_on_run_stage())
    # Same project.godot, changed imported asset: cache entry is reused but
    # candidate import still runs and refreshes the imported asset digest.
    (repo / "assets" / "hero.bin").write_bytes(b"asset-2")
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["ok"] is True
    assert rel["source"]["generation"] == 2
    cache = rel["result"]["cache"]
    assert cache["reused"] is True and cache["fresh_import"] is False
    assert cache["import_ran"] is True
    assert len(imports_on_run_stage()) == run_before + 1
    new_digest = fake_assets_digest(sd / "source")
    assert new_digest != old_digest
    assert (sd / "source" / ".godot" / "assets.sha").read_text() == new_digest
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_text() == new_digest

    # Park, then change engine identity: parked restore must re-resolve cache
    # identity and re-import instead of launching with the stale cache.
    formal_insert(harness["owners_db"], "active")
    cp = cli(harness, "look", sid)
    parked = parse_single(cp)
    assert cp.returncode != 0 and parked["status"] == "parked"
    formal_clear(harness["owners_db"])
    wait_until(lambda: read_state(harness, sid)["runtime"]["state"] == "parked")
    old_key = read_state(harness, sid)["cache"]["cache_key"]
    src_imports_before = len(imports_on_source())
    set_fake_config(harness, version="4.9.0.stable")
    cp = cli(harness, "look", sid)
    restored = parse_single(cp)
    assert cp.returncode == 0 and restored["ok"] is True
    assert restored["runtime"]["verified"] is True
    st = read_state(harness, sid)
    assert st["cache"]["cache_key"] != old_key
    assert st["cache"]["reused"] is False and st["cache"]["fresh_import"] is True
    assert st["cache"]["engine_version"] == "4.9.0.stable"
    assert len(imports_on_source()) == src_imports_before + 1
    assert (sd / "source" / ".godot" / "assets.sha").read_text() == new_digest
    assert restored["evidence"]["state_snapshot"]["label"] == "asset-v1"


# ── 17. verified process control + residual preservation/refusal ─────────────
def test_process_verification_tamper_residual_preserve_and_reconcile(harness):
    from types import SimpleNamespace
    from aitelier.dev_preview.runtime import stop_runtime

    harness["env"]["AITELIER_DEV_PREVIEW_STOP_WAIT_SEC"] = "0.15"
    repo = make_repo(harness["authorized"], "game", {"label.txt": "verify"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    original = read_state(harness, sid)
    original_runtime = json.loads(json.dumps(original["runtime"]))
    pids = [p["pid"] for p in original_runtime["processes"]]
    assert len(pids) == 3 and all(pid_alive(p) for p in pids)

    # Unit: a live unrelated process that matches start ticks & boot id is
    # still never signalled unless its cmdline proves the expected role.
    unrelated = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        fake_sdir = harness["root"] / "fake-session"
        fake_sid = "dp_" + "0" * 16
        # Its supplied cmd_markers match the unrelated command, but ownership
        # markers are independently derived from the expected executable+path.
        fake_rec = {"role": "godot", "pid": unrelated.pid, "pgid": unrelated.pid,
                    "boot_id": boot_id(),
                    "process_start_ticks": proc_start_ticks(unrelated.pid),
                    "cmd_markers": ["sleep", "60"]}
        cfg = SimpleNamespace(stop_wait_sec=0.1, godot_bin="godot",
                              xvfb_bin="Xvfb")
        res = stop_runtime(cfg, {"state": "running", "processes": [fake_rec]},
                           session_dir=fake_sdir, session_id=fake_sid)
        assert res["stopped"] is False
        assert res["residual_processes"][0]["status"] == "unknown"
        assert pid_alive(unrelated.pid)
        for bad in (
            {**fake_rec, "pgid": 1},
            {**fake_rec, "pid": 1, "pgid": 1},
            {**fake_rec, "boot_id": "unknown"},
            {**fake_rec, "boot_id": ""},
        ):
            assert stop_runtime(cfg, {"state": "running", "processes": [bad]},
                                session_dir=fake_sdir,
                                session_id=fake_sid)["stopped"] is False
            assert pid_alive(unrelated.pid)
        # Wrong session context also invalidates independent ownership markers.
        assert stop_runtime(cfg, {"state": "running", "processes": [fake_rec]},
                            session_dir=harness["root"] / "other-session",
                            session_id=fake_sid)["stopped"] is False
        assert pid_alive(unrelated.pid)

        # Tamper recorded identity of xvfb/godot (keep expected godot identity
        # for later reconcile): stop preserves them as residual and never
        # signals those unverified records.
        xvfb_pid = next(p["pid"] for p in original_runtime["processes"]
                        if p["role"] == "xvfb")
        godot_pid = next(p["pid"] for p in original_runtime["processes"]
                         if p["role"] == "godot")
        st = read_state(harness, sid)
        for p in st["runtime"]["processes"]:
            if p["role"] in ("xvfb", "godot"):
                p["boot_id"] = "tampered-boot-id"
        (sd / "state.json").write_text(json.dumps(st))
        cp = cli(harness, "stop", sid)
        stop_err = parse_single(cp)
        assert cp.returncode != 0 and stop_err["ok"] is False
        assert stop_err["refusal"]["code"] == "residual_processes"
        assert stop_err["result"]["stopped"] is False
        assert len(stop_err["result"]["residual_processes"]) == 2
        assert pid_alive(xvfb_pid) and pid_alive(godot_pid)
        st_after = read_state(harness, sid)
        assert st_after["runtime"]["state"] == "failed"
        assert st_after["runtime"]["residual_unconfirmed"] is True
        assert len(st_after["runtime"]["processes"]) == 2

        cp = cli(harness, "look", sid)
        refused = parse_single(cp)
        assert cp.returncode != 0 and refused["ok"] is False
        assert refused["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
        assert refused["refusal"]["needs_reconciliation"] is True
        assert refused["evidence"]["screenshots"] == []
        assert pid_alive(xvfb_pid) and pid_alive(godot_pid)

        # Explicit reconciliation (restore valid records) lets stop clean up.
        st_after["runtime"] = original_runtime
        (sd / "state.json").write_text(json.dumps(st_after))
        cp = cli(harness, "stop", sid)
        stopped = parse_single(cp)
        assert cp.returncode == 0 and stopped["ok"] is True
        assert stopped["result"]["stopped"] is True
        assert stopped["result"]["residual_processes"] == []
        assert not any(pid_alive(p) for p in pids)
        assert pid_alive(unrelated.pid)
        final = read_state(harness, sid)
        assert final["runtime"]["state"] == "stopped"
        assert not final["runtime"].get("residual_unconfirmed")

        # Parking with unconfirmed records preserves residual and refuses restore.
        repo2 = make_repo(harness["authorized"], "game2", {"label.txt": "park-verify"})
        sid2, _ = start_session(harness, repo2)
        sd2 = session_dir(harness, sid2)
        orig2 = read_state(harness, sid2)
        orig_rt2 = json.loads(json.dumps(orig2["runtime"]))
        pids2 = [p["pid"] for p in orig_rt2["processes"]]
        assert len(pids2) == 3 and all(pid_alive(p) for p in pids2)
        tampered = json.loads(json.dumps(orig2))
        for p in tampered["runtime"]["processes"]:
            if p["role"] in ("xvfb", "godot"):
                p["boot_id"] = "tampered-boot-id"
        (sd2 / "state.json").write_text(json.dumps(tampered))
        formal_insert(harness["owners_db"], "active")
        wait_until(lambda: read_state(harness, sid2)["runtime"].get(
            "residual_unconfirmed") is True, timeout=12)
        st2 = read_state(harness, sid2)
        assert st2["runtime"]["state"] == "failed"
        assert len(st2["runtime"]["residual_processes"]) >= 2
        godot_pid = orig_rt2["pid"]
        assert pid_alive(godot_pid)
        assert pid_alive(orig_rt2["processes"][0]["pid"])
        formal_clear(harness["owners_db"])
        cp = cli(harness, "look", sid2)
        refused2 = parse_single(cp)
        assert cp.returncode != 0 and refused2["ok"] is False
        assert refused2["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
        assert refused2["refusal"]["needs_reconciliation"] is True
        assert refused2["evidence"]["screenshots"] == []
        assert pid_alive(godot_pid)
        # Reconcile and stop cleanup.
        st2["runtime"] = orig_rt2
        (sd2 / "state.json").write_text(json.dumps(st2))
        cp = cli(harness, "stop", sid2)
        stopped2 = parse_single(cp)
        assert cp.returncode == 0 and stopped2["result"]["stopped"] is True
        assert not any(pid_alive(p) for p in pids2)
        assert pid_alive(unrelated.pid)
    finally:
        unrelated.kill()
        unrelated.wait()


# ── 18. reply validation faults never claim a fresh screenshot ──────────────
def test_reply_validation_faults_no_fresh_frame(harness):
    expected = {
        "no_reply_id": ("runtime_mismatch", "runtime_absent"),
        "wrong_pid": ("runtime_mismatch", "runtime_absent"),
        "bad_png": ("capture_failed", "runtime_absent"),
        "generation_float": ("runtime_mismatch", "stale_generation"),
        "ok_string": ("runtime_mismatch", "runtime_absent"),
        "reply_id_number": ("runtime_mismatch", "runtime_absent"),
        "bad_png_struct": ("capture_failed", "runtime_absent"),
        "exit_after_reply": ("runtime_absent", "runtime_absent"),
    }
    for fault, (code, blocked) in expected.items():
        set_fake_config(harness, reply_fault=fault)
        repo = make_repo(harness["authorized"], f"game-{fault}",
                         {"label.txt": fault})
        sid, _ = start_session(harness, repo)
        sd = session_dir(harness, sid)
        cp = cli(harness, "look", sid)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False, (fault, env)
        assert env["refusal"]["code"] == code, (fault, env["refusal"])
        assert env["refusal"]["blocked_by"] == blocked
        assert env["evidence"]["screenshots"] == []
        assert evidence_shots(harness, sid) == []
        assert not list((sd / "evidence").glob("*.png"))
        assert all(r["status"] != "active" for r in read_slots(harness))
        st = read_state(harness, sid)
        if fault != "exit_after_reply":
            # The rejected request did not kill our runtime, and still claimed
            # no fresh screenshot; evidence stays empty.
            assert st["runtime"]["state"] == "running"
            assert pid_alive(st["runtime"]["pid"])
            assert evidence_shots(harness, sid) == []
        else:
            assert st["runtime"]["state"] != "running"
        set_fake_config(harness, reply_fault=None)


# ── 19. concurrent observations serialize evidence/state safely ─────────────
def test_concurrent_observations_unique_evidence_and_valid_state(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "concurrent"})
    sid, _ = start_session(harness, repo)
    env_q = {
        "AITELIER_PREVIEW_SLOTS": "2",
        "AITELIER_PREVIEW_QUEUE_MAX": "4",
        "AITELIER_PREVIEW_QUEUE_WAIT_SEC": "10",
        "AITELIER_PREVIEW_SLOT_POLL_SEC": "0.02",
        "FAKE_WAIT_FRAMES_SEC": "0.01",
    }
    procs = [subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 40}])],
        cwd=str(REPO_ROOT), env={**harness["env"], **env_q},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        stdin=subprocess.DEVNULL) for _ in range(4)]
    try:
        results = []
        for pr in procs:
            out, err = pr.communicate(timeout=25)
            env = parse_single(subprocess.CompletedProcess(pr.args, pr.returncode,
                                                           out, err))
            assert pr.returncode == 0 and env["ok"] is True, (pr.returncode, env, err)
            assert env["evidence"]["screenshots"], env
            results.append(env)
    finally:
        for pr in procs:
            if pr.poll() is None:
                pr.kill()
                pr.wait(timeout=5)
    paths = []
    for env in results:
        for shot in env["evidence"]["screenshots"]:
            p = Path(shot["path"])
            assert p.is_file() and not p.is_symlink()
            assert p.parent == session_dir(harness, sid) / "evidence"
            data = p.read_bytes()
            assert shot["bytes"] == len(data)
            assert shot["sha256"] == hashlib.sha256(data).hexdigest()
            assert shot["fresh"] is True and shot["generation"] == 1
            paths.append(p)
    assert len(paths) == 4 and len(set(paths)) == 4
    shots_on_disk = evidence_shots(harness, sid)
    assert sorted(shots_on_disk) == sorted(paths)
    st = read_state(harness, sid)
    assert st["session_id"] == sid and st["generation"] == 1
    assert st["evidence_seq"] == 4
    assert all(r["status"] != "active" for r in read_slots(harness))
    assert read_queue(harness) == []


# ── 20. resident watcher, web export yield, templates visibility ────────────
def test_watcher_idle_park_web_export_formal_yield_and_templates(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "watcher"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    st = read_state(harness, sid)
    pids = [p["pid"] for p in st["runtime"]["processes"]]
    assert len(pids) == 3 and all(pid_alive(p) for p in pids)
    watcher_proc = next(p for p in st["runtime"]["processes"]
                        if p["role"] == "watcher")
    raw_env = Path(f"/proc/{watcher_proc['pid']}/environ").read_bytes()
    watcher_env_keys = [part.split(b"=", 1)[0].decode() for part in
                        raw_env.split(b"\x00") if b"=" in part]
    assert "AITELIER_TEST_SECRET_TOKEN" not in watcher_env_keys
    allowed_watcher = (
        "PATH", "LC_ALL", "LANG", "PYTHONPATH", "HOME", "TMPDIR",
        "PYTHONDONTWRITEBYTECODE",
        "AITELIER_DEV_PREVIEW_OWNER", "AITELIER_DEV_PREVIEW_WORKER_ID",
        "AITELIER_DEV_PREVIEW_PROJECT", "AITELIER_DEV_PREVIEW_ATTEMPT",
        "AITELIER_DEV_PREVIEW_WATCH_TOKEN",
        "AITELIER_DEV_PREVIEW_STATE_ROOT",
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB",
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK",
        "GODOT_LIFECYCLE_DB", "GODOT_DEPLOYMENT_LOCK",
        "GODOT_RENDER_EFFECT_LOCK",
        "AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR",
        "AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS",
        "AITELIER_DEV_PREVIEW_FORMAL_POLL_SEC",
        "AITELIER_DEV_PREVIEW_STOP_WAIT_SEC",
        "AITELIER_DEV_PREVIEW_START_WAIT_SEC",
        "AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE",
        "AITELIER_DEV_PREVIEW_REGISTRATION_FD",
        "AITELIER_PREVIEW_SLOTS", "AITELIER_PREVIEW_LEASE_SEC",
        "AITELIER_PREVIEW_HEARTBEAT_SEC", "GODOT_BIN",
        "AITELIER_DEV_PREVIEW_XVFB_BIN")
    for key in watcher_env_keys:
        assert key.startswith(allowed_watcher), key
    cp = cli(harness, "health", "--session", sid)
    health = parse_single(cp)["result"]
    assert health["worker"]["resident"] is False
    assert health["worker"]["scope"] == "cli-invocation"
    assert health["sessions"][0]["runtime_live"] is True
    assert health["sessions"][0]["watcher_live"] is True
    assert health["sessions"][0]["residual_unconfirmed"] is False

    # Formal demand appearing after start parks the idle runtime with no command.
    formal_insert(harness["owners_db"], "active")
    wait_until(lambda: read_state(harness, sid)["runtime"]["state"] == "parked",
               timeout=15)
    wait_until(lambda: not any(pid_alive(p) for p in pids), timeout=12)
    parked = read_state(harness, sid)
    assert parked["runtime"]["state"] == "parked"
    assert parked["runtime"]["processes"] == []
    assert parked["runtime"]["parked_reason"] == "formal_render_owner"
    assert parked["generation"] == 1
    assert (sd / "source" / "label.txt").read_text() == "watcher"
    assert (sd / "manifest.json").is_file() and (sd / "cache" / "identity.json").is_file()
    assert evidence_shots(harness, sid) == []
    cp = cli(harness, "health", "--session", sid)
    hp = parse_single(cp)["result"]
    assert hp["sessions"][0]["runtime_live"] is False
    assert hp["sessions"][0]["watcher_live"] is False
    assert hp["sessions"][0]["residual_unconfirmed"] is False
    # Clear demand and restore on look.
    formal_clear(harness["owners_db"])
    cp = cli(harness, "look", sid)
    restored = parse_single(cp)
    assert cp.returncode == 0 and restored["ok"] is True
    assert restored["runtime"]["verified"] is True
    assert restored["evidence"]["state_snapshot"]["label"] == "watcher"

    # Web export yields promptly to formal demand (polling, own-child kill).
    set_fake_config(harness, web_export_delay_sec=20.0)
    worker = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "check", sid, "--web"],
        cwd=str(REPO_ROOT), env=harness["env"], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    export_pid = None
    try:
        wait_until(lambda: any(r["kind"] == "web_export_start"
                               for r in record_lines(harness)), timeout=8)
        start_rec = [r for r in record_lines(harness)
                     if r["kind"] == "web_export_start"][-1]
        export_pid = start_rec["pid"]
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness)),
                   timeout=5)
        t0 = time.monotonic()
        formal_insert(harness["owners_db"], "active")
        out, err = worker.communicate(timeout=30)
        elapsed = time.monotonic() - t0
        env = parse_single(subprocess.CompletedProcess(worker.args, worker.returncode,
                                                       out, err))
        assert worker.returncode != 0 and env["ok"] is False
        assert env["status"] == "parked"
        assert env["refusal"]["blocked_by"] == "formal_render_owner"
        assert elapsed < 12.0, elapsed
        wait_until(lambda: not pid_alive(export_pid), timeout=5)
        assert all(r["status"] != "active" for r in read_slots(harness))
        assert read_queue(harness) == []
        assert not (sd / "evidence" / "web" / "index.html").exists()
        assert read_state(harness, sid)["runtime"]["state"] == "parked"
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)
        formal_clear(harness["owners_db"])

    # Installed templates are visible in the private HOME; export succeeds.
    set_fake_config(harness, web_export_delay_sec=0.0)
    cp = cli(harness, "check", sid, "--web")
    web = parse_single(cp)
    assert cp.returncode == 0 and web["ok"] is True
    wr = web["result"]["web"]
    assert wr["exported"] is True and wr["published"] is False
    assert wr["templates_visible"] is True
    recs = [r for r in record_lines(harness) if r["kind"] == "web_export"]
    assert recs and recs[-1]["templates_visible"] is True
    assert "export_templates" in recs[-1]["templates"]
    assert recs[-1]["templates"].startswith(str(sd / "tmp"))
    shared_before = tree_snapshot(harness["templates"])
    shared_mtime_before = harness["templates"].stat().st_mtime_ns
    cp = cli(harness, "check", sid, "--web")
    assert cp.returncode == 0
    recs2 = [r for r in record_lines(harness) if r["kind"] == "web_export"]
    priv = Path(recs2[-1]["templates"])
    assert str(priv).startswith(str(sd / "tmp"))
    assert recs2[-1]["templates"] != str(harness["templates"])
    assert not priv.exists()  # stage-scoped private copy removed after check
    assert tree_snapshot(harness["templates"]) == shared_before
    assert harness["templates"].stat().st_mtime_ns == shared_mtime_before
    assert (sd / "evidence" / "web" / "index.html").is_file()
    assert all(r["status"] != "active" for r in read_slots(harness))

    # Missing templates do not unconditionally succeed: fake verifies visibility.
    cp = cli(harness, "check", sid, "--web", env_override={
        "AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR":
            str(harness["root"] / "missing-templates")})
    missing = parse_single(cp)
    assert cp.returncode != 0 and missing["ok"] is False
    assert missing["refusal"]["code"] == "web_export_failed"
    assert missing["result"]["web"]["exported"] is False
    assert missing["result"]["web"]["templates_visible"] is False
    failed = [r for r in record_lines(harness) if r["kind"] == "web_export_failed"]
    assert failed and failed[-1]["reason"] == "no templates"
    assert all(r["status"] != "active" for r in read_slots(harness))

    # Cancel (SIGINT) during web export kills only the export child, releases
    # the slot, and returns cancelled/not rendered.
    set_fake_config(harness, web_export_delay_sec=8.0)
    start_before = len([r for r in record_lines(harness)
                        if r["kind"] == "web_export_start"])
    worker2 = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "check", sid, "--web"],
        cwd=str(REPO_ROOT), env=harness["env"], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: len([r for r in record_lines(harness)
                                if r["kind"] == "web_export_start"]) > start_before,
                   timeout=8)
        start_rec2 = [r for r in record_lines(harness)
                      if r["kind"] == "web_export_start"][-1]
        export_pid2 = start_rec2["pid"]
        wait_until(lambda: any(r["status"] == "active"
                               for r in read_slots(harness)), timeout=5)
        os.kill(worker2.pid, signal.SIGINT)
        out2, err2 = worker2.communicate(timeout=15)
        env2 = parse_single(subprocess.CompletedProcess(worker2.args,
                                                        worker2.returncode,
                                                        out2, err2))
        assert worker2.returncode == 130, (worker2.returncode, env2, err2)
        assert env2["ok"] is False and env2["status"] == "refused"
        assert env2["refusal"]["code"] == "cancelled"
        assert env2["refusal"]["blocked_by"] == "cancelled"
        wait_until(lambda: not pid_alive(export_pid2), timeout=5)
        assert all(r["status"] != "active" for r in read_slots(harness))
    finally:
        set_fake_config(harness, web_export_delay_sec=0.0)
        if worker2.poll() is None:
            worker2.kill()
            worker2.wait(timeout=5)


# ── 21. finite timeout validation + dead NULL/NaN queue row reaping ─────────
def test_timeout_validation_and_null_queue_rows_pruned(harness, monkeypatch):
    from aitelier.dev_preview.config import PreviewError, load_config
    from aitelier.dev_preview.slots import SlotLedger

    repo = make_repo(harness["authorized"], "game", {"label.txt": "timeout"})
    sid, _ = start_session(harness, repo)
    before_state = tree_snapshot(harness["state"])
    before_records = len(record_lines(harness))
    for args in (
        ("look", sid, "--timeout", "nan"),
        ("look", sid, "--timeout", "inf"),
        ("look", sid, "--timeout", "-inf"),
        ("play", sid, "--actions", '[{"type":"wait_frames","frames":1}]',
         "--timeout", "NaN"),
        ("check", sid, "--web", "--timeout", "Infinity"),
    ):
        cp = cli(harness, *args)
        env = parse_single(cp)
        assert cp.returncode == 2 and env["ok"] is False
        assert env["status"] == "refused"
        assert env["refusal"]["code"] == "invalid_argument"
        assert env["refusal"]["blocked_by"] == "not_authorized"
    assert tree_snapshot(harness["state"]) == before_state
    assert len(record_lines(harness)) == before_records

    # Direct acquire also refuses non-finite timeouts before touching state.
    for key, value in harness["env"].items():
        if isinstance(value, str):
            monkeypatch.setenv(key, value)
    fresh_state = harness["root"] / "acquire-fresh-state"
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(fresh_state))
    cfg = load_config()
    ledger = SlotLedger(cfg)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(PreviewError) as exc:
            ledger.acquire(session_id="dp_" + "0" * 16, generation=1,
                           action="look", timeout=bad,
                           cancel_check=lambda: False,
                           formal_check=lambda: {"formal_demand": False})
        assert exc.value.code == "invalid_argument"
        assert exc.value.exit_code == 2
    assert not fresh_state.exists()

    # Seed dead waiter rows (NULL, NaN->NULL, expired) and prove admission
    # works with queue_max=0 because stale rows are pruned first.
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0
    db = harness["state"] / "preview-slots.sqlite3"
    conn = sqlite3.connect(db)
    try:
        now = time.time()
        conn.executemany(
            "INSERT INTO queue (waiter_id,session_id,owner_id,worker_id,action,"
            "created_at,expires_at) VALUES (?,?,?,?,?,?,?)",
            [("dp-wait-null", "dp_" + "0" * 16, "dead-owner-null", "worker-1",
              "look", now - 50, None),
             ("dp-wait-nan", "dp_" + "0" * 16, "dead-owner-nan", "worker-1",
              "look", now - 40, float("nan")),
             ("dp-wait-expired", "dp_" + "0" * 16, "dead-owner-expired",
              "worker-1", "look", now - 30, now - 10)])
        conn.commit()
    finally:
        conn.close()
    seeded = read_queue(harness)
    assert len(seeded) == 3
    by_waiter = {r["waiter_id"]: r for r in seeded}
    assert by_waiter["dp-wait-null"]["expires_at"] is None
    assert by_waiter["dp-wait-nan"]["expires_at"] is None
    assert isinstance(by_waiter["dp-wait-expired"]["expires_at"], float)
    cp = cli(harness, "look", sid, env_override={
        "AITELIER_PREVIEW_SLOTS": "1", "AITELIER_PREVIEW_QUEUE_MAX": "0"})
    ok = parse_single(cp)
    assert cp.returncode == 0 and ok["ok"] is True, ok
    assert read_queue(harness) == []
    assert all(r["status"] != "active" for r in read_slots(harness))


# ── 22. envelope hard bound for huge compile errors / unknown command ───────
def test_envelope_huge_compile_errors_and_oversized_unknown_command(harness):
    from aitelier.dev_preview.envelope import render_envelope

    repo = make_repo(harness["authorized"], "game", {"label.txt": "envelope"})
    sid, _ = start_session(harness, repo)
    for i in range(10):
        (repo / f"broken_{i}.gd").write_text(
            "extends Node\nvar x = BROKEN_SYNTAX " + ("x" * 24000) + "\n")
    cp = cli(harness, "check", sid)
    bad = parse_single(cp)
    assert cp.returncode != 0 and bad["ok"] is False
    assert bad["refusal"]["code"] == "compile_failed"
    assert "errors" not in bad["refusal"]
    assert len(bad["refusal"]["detail"]) <= 512
    assert len(bad["refusal"]["error"]) <= 256
    assert len(cp.stdout.encode("utf-8")) <= 16384
    assert bad["limits"].get("truncated") is True
    errs = bad["result"]["errors"]
    assert isinstance(errs, list) and 1 <= len(errs) <= 8
    assert bad["result"].get("errors_truncated") is True
    for e in errs:
        assert e["file"] and e["file"].startswith("res://")
        assert isinstance(e["line"], int)
        assert len(e["msg"].encode("utf-8")) <= 256
    assert not any("x" * 300 in cp.stdout for _ in [0])

    # Oversized unknown command is clipped and bounded.
    huge_cmd = "q" * 30000
    cp = cli(harness, huge_cmd)
    unknown = parse_single(cp)
    assert cp.returncode == 2 and unknown["ok"] is False
    assert unknown["status"] == "refused"
    assert unknown["refusal"]["code"] == "invalid_argument"
    assert len(unknown["command"]) <= 64
    assert unknown["command"] == "q" * 64
    assert len(cp.stdout.encode("utf-8")) <= 16384

    # Direct adversarial envelope forces the hard-minimal fallback.
    huge = "H" * 100000
    synthetic = {
        "schema": "dev-preview-session/v0",
        "command": huge,
        "ok": False,
        "status": "failed" * 1000,
        "timestamp_utc": "2026-01-01T00:00:00.000Z",
        "identity": {"session_id": huge, "worker_id": huge, "attempt_id": huge,
                     "project_id": huge, "owner": huge, "operation_id": huge},
        "source": {"commit": huge, "tree": huge},
        "slot": {"slot_id": 1, "owner": huge},
        "runtime": {"state": huge, "pid": 123, "render_gl_device": huge},
        "result": {"errors": [{"msg": huge, "file": huge, "line": 1}] * 20},
        "evidence": {"screenshots": [{"path": huge, "sha256": huge, "bytes": 1,
                                      "width": 1, "height": 1, "generation": 1,
                                      "fresh": True}],
                     "logs": [{"stream": "stdout", "tail": huge}],
                     "state_snapshot": {"blob": huge}},
        "refusal": {"code": "compile_failed", "blocked_by": "compile_failed",
                    "detail": huge, "error": huge},
        "limits": {"response_bytes": 16384, "log_tail_bytes": 4096,
                   "screenshot_base64": False},
    }
    out = render_envelope(synthetic)
    assert len(out.encode("utf-8")) <= 16384
    parsed = json.loads(out)
    assert parsed["schema"] == "dev-preview-session/v0"
    assert parsed["ok"] is False
    assert parsed["limits"].get("truncated") is True
    assert parsed["refusal"]["code"] == "compile_failed"
    assert set(parsed["identity"]) >= {"session_id", "worker_id", "attempt_id",
                                       "project_id", "owner", "operation_id"}


# ── 23. unprovable boot ids never allow slot reclamation ────────────────────
def test_boot_identity_unknown_not_reclaimed_but_same_boot_gone_is(harness):
    from aitelier.dev_preview.slots import recorded_process_status

    child = subprocess.Popen(["sleep", "60"])
    try:
        ticks = proc_start_ticks(child.pid)
        assert recorded_process_status(child.pid, ticks, boot_id()) == "live"
        child.kill()
        child.wait(timeout=5)
        dead_pid = child.pid
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
    assert recorded_process_status(dead_pid, ticks, boot_id()) == "gone"
    for unprovable in (None, "", "unknown", "other-boot"):
        assert recorded_process_status(dead_pid, ticks, unprovable) == "unknown"
    # Unknown != unknown: even two missing/unknown boot ids never prove gone.
    assert recorded_process_status(dead_pid, ticks, None) == \
        recorded_process_status(dead_pid, ticks, "unknown")

    repo = make_repo(harness["authorized"], "game", {"label.txt": "boot"})
    sid, _ = start_session(harness, repo)
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0
    now = time.time()

    def seed(boot_value):
        write_slot(harness, slot_id=1, status="active", owner_id="dp-slot-dead",
                   worker_id="worker-1", session_id="dp_" + "0" * 16,
                   pid=dead_pid, boot_id=boot_value,
                   process_start_ticks=ticks, lease_expires_at=now - 60,
                   heartbeat_at=now - 60, generation=1, reason=None,
                   operation_id="op-dead", action="look",
                   started_at=now - 60, ended_at=None)

    for boot_value in ("unknown", None):
        seed(boot_value)
        cp = cli(harness, "look", sid)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["code"] == "owner_lost_requires_reconciliation"
        assert env["refusal"]["needs_reconciliation"] is True
        row = [r for r in read_slots(harness) if r["slot_id"] == 1][0]
        assert row["status"] == "owner_lost"
        assert row["reason"] == "lease_expired_owner_unknown"

    # Same non-empty boot + verified gone permits reclamation and admission.
    seed(boot_id())
    cp = cli(harness, "look", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    rows = read_slots(harness)
    assert not any(r["status"] == "owner_lost" for r in rows)
    assert all(r["status"] != "active" for r in rows)
    assert read_queue(harness) == []


# ── 24. GL device is observed, never fabricated ─────────────────────────────
def test_gl_device_not_fabricated_when_unobserved(harness):
    set_fake_config(harness, gl_device="")
    repo = make_repo(harness["authorized"], "game", {"label.txt": "no-gl"})
    sid, started = start_session(harness, repo)
    assert started["runtime"]["render_gl_device"] is None
    cp = cli(harness, "look", sid)
    look = parse_single(cp)
    assert cp.returncode == 0 and look["runtime"]["render_gl_device"] is None
    cp = cli(harness, "health")
    health = parse_single(cp)["result"]
    assert health["render_backend"]["device"] is None
    assert health["render_backend"]["gl_device"] == "not_observed"
    assert read_state(harness, sid)["runtime"]["render_gl_device"] is None


# ── 25. cancel preserves residual records and refuses restore ───────────────
def test_cancel_preserves_unconfirmed_residual_records(harness):
    harness["env"]["AITELIER_DEV_PREVIEW_STOP_WAIT_SEC"] = "0.1"
    repo = make_repo(harness["authorized"], "game", {"label.txt": "cancel"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    orig = read_state(harness, sid)
    orig_rt = json.loads(json.dumps(orig["runtime"]))
    pids = [p["pid"] for p in orig_rt["processes"]]
    req_before = len([r for r in record_lines(harness) if r["kind"] == "request"])
    runner = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "play", sid, "--actions",
         json.dumps([{"type": "wait_frames", "frames": 600}])],
        cwd=str(REPO_ROOT), env=harness["env"], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: any(r["status"] == "active" for r in read_slots(harness))
                   and len([r for r in record_lines(harness)
                            if r["kind"] == "request"]) > req_before, timeout=20)
        # Tamper the xvfb record while the request is in flight (godot keeps
        # the admitted identity): cancel cleanup must preserve the unconfirmed
        # record as residual rather than clearing state.
        xvfb_pid = next(p["pid"] for p in orig_rt["processes"]
                        if p["role"] == "xvfb")
        tampered = read_state(harness, sid)
        for p in tampered["runtime"]["processes"]:
            if p["role"] == "xvfb":
                p["boot_id"] = "tampered-boot-id"
        (sd / "state.json").write_text(json.dumps(tampered))
        os.kill(runner.pid, signal.SIGINT)
        out, err = runner.communicate(timeout=15)
        env = parse_single(subprocess.CompletedProcess(runner.args, runner.returncode,
                                                       out, err))
        assert runner.returncode == 130 and env["ok"] is False
        assert env["refusal"]["code"] == "cancelled"
        assert env["evidence"]["screenshots"] == []
        st = read_state(harness, sid)
        assert st["runtime"]["state"] == "failed"
        assert st["runtime"]["residual_unconfirmed"] is True
        assert any(r.get("role") == "xvfb" for r in
                   st["runtime"]["residual_processes"])
        assert pid_alive(xvfb_pid)
        cp = cli(harness, "look", sid)
        refused = parse_single(cp)
        assert cp.returncode != 0 and refused["ok"] is False
        assert refused["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
        assert refused["evidence"]["screenshots"] == []
        assert pid_alive(xvfb_pid)
        # Reconcile and explicit stop cleanup.
        st["runtime"] = orig_rt
        (sd / "state.json").write_text(json.dumps(st))
        cp = cli(harness, "stop", sid)
        stopped = parse_single(cp)
        assert cp.returncode == 0 and stopped["result"]["stopped"] is True
        assert not any(pid_alive(p) for p in pids)
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait(timeout=5)


# ── regression: review findings ─────────────────────────────────────────────
def _inproc_cfg(monkeypatch, harness, **overrides):
    for k, v in harness["env"].items():
        monkeypatch.setenv(k, str(v))
    for k, v in overrides.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, str(v))
    from aitelier.dev_preview.config import load_config
    return load_config()


def _replace_gen_via_cli(harness, repo: Path, sid: str, label: str):
    (repo / "label.txt").write_text(label)
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0, (cp.returncode, env.get("refusal"), cp.stderr)
    st = read_state(harness, sid)
    return st["generation"], st["runtime"]["pid"], env


def test_internal_watcher_requires_registered_identity_and_never_emits_empty(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "watch"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    st_before = (sd / "state.json").read_bytes()
    pids = [p["pid"] for p in read_state(harness, sid)["runtime"]["processes"]]
    assert all(pid_alive(p) for p in pids)

    # Missing caller identity: structured bounded JSON refusal, not empty stdout.
    cp = cli(harness, "_watch", env_override={
        "AITELIER_DEV_PREVIEW_OWNER": None,
        "AITELIER_DEV_PREVIEW_WORKER_ID": None,
        "AITELIER_DEV_PREVIEW_ATTEMPT": None,
        "AITELIER_DEV_PREVIEW_PROJECT": None,
    })
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "not_authorized"
    assert len(cp.stdout.encode()) <= 16384

    # Valid identity but missing/wrong args: structured refusal, never empty.
    for bad_args in (["_watch"], ["_watch", sid, "extra"],
                     ["_watch", sid, "--state-root", str(harness["root"] / "other")]):
        cp = cli(harness, *bad_args)
        env = parse_single(cp)
        assert cp.returncode == 2 and env["ok"] is False
        assert env["refusal"]["code"] == "invalid_argument", bad_args
    for bad_sid in (str(sd), "not-a-session-id"):
        cp = cli(harness, "_watch", bad_sid)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["code"] == "not_authorized", bad_sid

    # Valid identity/args but missing or wrong token: not_authorized, no effect.
    for tok in (None, "0" * 32):
        cp = cli(harness, "_watch", sid, env_override={
            "AITELIER_DEV_PREVIEW_WATCH_TOKEN": tok,
            "AITELIER_DEV_PREVIEW_START_WAIT_SEC": "0.1",
        })
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["code"] == "not_authorized"
        assert (sd / "state.json").read_bytes() == st_before
        assert all(pid_alive(p) for p in pids)

    # Token registered for a different state root cannot authorize this one.
    other = harness["root"] / "other-state"
    cp = cli(harness, "_watch", sid, env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(other),
        "AITELIER_DEV_PREVIEW_START_WAIT_SEC": "0.1",
    })
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "not_authorized"
    assert not other.exists()
    assert (sd / "state.json").read_bytes() == st_before
    assert all(pid_alive(p) for p in pids)


def test_process_group_unknown_blocks_killpg_and_descendants_confirmed(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import runtime as rt

    repo = make_repo(harness["authorized"], "game", {"label.txt": "grp"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cfg = _inproc_cfg(monkeypatch, harness)
    st = read_state(harness, sid)
    good = json.loads(json.dumps(st["runtime"]))
    godot_pid = next(p["pid"] for p in good["processes"] if p["role"] == "godot")
    xvfb_pid = next(p["pid"] for p in good["processes"] if p["role"] == "xvfb")
    watcher_pid = next(p["pid"] for p in good["processes"] if p["role"] == "watcher")
    # Mutable record cmd_markers are ignored: an unrelated process with spoofed
    # matching markers derived from the record is still unknown.
    unrelated = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        spoof = {"role": "godot", "pid": unrelated.pid, "pgid": unrelated.pid,
                 "boot_id": boot_id(),
                 "process_start_ticks": proc_start_ticks(unrelated.pid),
                 "cmd_markers": [str(cfg.godot_bin), "--path", str(sd / "source")]}
        v = rt.verify_process_record(spoof, cfg, sd, sid, display=good.get("display"))
        assert v["status"] == "unknown"
    finally:
        unrelated.kill()
        unrelated.wait(timeout=5)
    # One unknown member makes the shared process group unauthorized: never killpg.
    tampered = json.loads(json.dumps(good))
    for p in tampered["processes"]:
        if p["role"] == "godot":
            p["boot_id"] = "tampered-boot-id"
    killpg_calls = []
    real_killpg = rt.os.killpg
    def spy_killpg(pgid, sig):
        killpg_calls.append((pgid, sig))
        return real_killpg(pgid, sig)
    monkeypatch.setattr(rt.os, "killpg", spy_killpg)
    try:
        res = rt.stop_runtime(cfg, tampered, "stopped", session_dir=sd, session_id=sid,
                              display=good.get("display"))
        assert res["stopped"] is False
        assert killpg_calls == []
        assert pid_alive(godot_pid)
        assert not pid_alive(xvfb_pid) and not pid_alive(watcher_pid)
        assert any(r.get("role") == "godot" and r.get("pid") == godot_pid
                   for r in res["residual_processes"])
    finally:
        try:
            os.kill(godot_pid, signal.SIGKILL)
        except OSError:
            pass
        # Restore session state to a stopped record so fixture cleanup is quiet.
        st2 = read_state(harness, sid)
        st2["runtime"] = {"state": "stopped", "mode": "windowed", "processes": []}
        (sd / "state.json").write_text(json.dumps(st2))

    # Leaders already gone but group members remain: synthetic residual, never success.
    calls = []
    monkeypatch.setattr(rt.os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))
    monkeypatch.setattr(rt, "verify_process_record",
                        lambda *a, **kw: {"status": "gone", "reason": ""})
    monkeypatch.setattr(rt, "_proc_group_members", lambda pgid: [99999] if pgid == 12345 else [])
    fake_rt = {"state": "running", "processes": [{
        "role": "godot", "pid": 12345, "pgid": 12345, "boot_id": boot_id(),
        "process_start_ticks": "1"}]}
    res2 = rt.stop_runtime(cfg, fake_rt, "stopped", session_dir=sd, session_id=sid)
    assert res2["stopped"] is False
    assert res2["residual_groups"] and res2["residual_groups"][0]["pgid"] == 12345
    assert any(r.get("role") == "process_group" for r in res2["residual_records"])
    assert calls == []
    assert rt.has_residual_records({"state": "failed", "processes": [],
                                    "residual_records": res2["residual_records"]})


def test_watcher_log_open_failure_cleans_launched_engine_and_propagates_residual(harness, monkeypatch):
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    repo = make_repo(harness["authorized"], "game", {"label.txt": "wl"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cp = cli(harness, "stop", sid)
    assert cp.returncode == 0
    cfg = _inproc_cfg(monkeypatch, harness)
    wlog = sd / "logs" / "watcher.log"
    if wlog.exists():
        wlog.unlink()
    wlog.mkdir()
    real_stop = sess.stop_runtime
    stop_calls = []
    def spy_stop(cfg_, runtime_, reason_, **kw):
        stop_calls.append((reason_, [p.get("pid") for p in runtime_.get("processes", [])]))
        return real_stop(cfg_, runtime_, reason_, **kw)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    start_resident_before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    try:
        with pytest.raises(PreviewError) as ei:
            sess._launch_runtime(cfg, sd, sid, 2, "windowed")
        err = ei.value
        assert err.code == "runtime_start_failed"
        assert stop_calls and "runtime_start_failed" in stop_calls[0][0]
        assert any(rid for rid in stop_calls[0][1])
        for pid in stop_calls[0][1]:
            assert not pid_alive(pid)
        assert not err.extra.get("residual_records")
        resident_new = [r for r in record_lines(harness) if r["kind"] == "resident"][start_resident_before:]
        assert all(not pid_alive(r["pid"]) for r in resident_new)
    finally:
        if wlog.is_dir():
            wlog.rmdir()
        wlog.write_text("")

    # If cleanup cannot be confirmed, _launch_runtime must surface the residual.
    def fake_stop(cfg_, runtime_, reason_, **kw):
        res = real_stop(cfg_, runtime_, reason_, **kw)
        return {"stopped": False,
                "residual_processes": [{"role": "godot", "pid": 424242,
                                        "status": "unknown", "reason": "injected"}],
                "residual_records": [{"role": "godot", "pid": 424242,
                                      "status": "unknown", "reason": "injected"}],
                "residual_groups": [], "killed": False}
    monkeypatch.setattr(sess, "stop_runtime", fake_stop)
    wlog.unlink()
    wlog.mkdir()
    try:
        with pytest.raises(PreviewError) as ei2:
            sess._launch_runtime(cfg, sd, sid, 3, "windowed")
        err2 = ei2.value
        assert err2.code == "runtime_start_failed"
        assert err2.extra.get("residual_records")
        assert err2.needs_reconciliation is True
        for pid in [r["pid"] for r in record_lines(harness) if r["kind"] == "resident"]:
            assert not pid_alive(pid)
    finally:
        if wlog.is_dir():
            wlog.rmdir()
        wlog.write_text("")


def test_observation_interleavings_never_stop_or_dispatch_to_replacement(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.runtime import RequestCancelled

    repo = make_repo(harness["authorized"], "game", {"label.txt": "g1"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cfg = _inproc_cfg(monkeypatch, harness)
    ctx = sess.CommandContext(cfg, "look")
    args = SimpleNamespace(session_id=sid, timeout=None)
    state = read_state(harness, sid)
    baseline_gen, baseline_pid = state["generation"], state["runtime"]["pid"]
    shots0 = len(evidence_shots(harness, sid))
    assert baseline_gen == 1 and pid_alive(baseline_pid)

    # 1) cancel while a replacement gen+1 is already running.
    def cancel_and_replace(*a, **kw):
        new = _replace_gen_via_cli(harness, repo, sid, "g2")
        assert new[0] == baseline_gen + 1 and new[1] != baseline_pid
        raise RequestCancelled()
    monkeypatch.setattr(sess, "make_request", cancel_and_replace)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, args)
    assert ei.value.code == "cancelled"
    st = read_state(harness, sid)
    new_gen, new_pid = st["generation"], st["runtime"]["pid"]
    assert new_gen == 2 and new_pid != baseline_pid and pid_alive(new_pid)
    assert st["runtime"]["state"] == "running" and not st["runtime"].get("residual_unconfirmed")
    assert len(evidence_shots(harness, sid)) == shots0
    assert all(r["status"] != "active" for r in read_slots(harness))

    # 2) action timeout while replacement gen+1 is running.
    baseline_gen, baseline_pid = new_gen, new_pid
    def timeout_and_replace(*a, **kw):
        new = _replace_gen_via_cli(harness, repo, sid, "g3")
        assert new[0] == baseline_gen + 1 and new[1] != baseline_pid
        raise PreviewError("action_timeout", "injected timeout", status="failed",
                           blocked_by="runtime_absent")
    monkeypatch.setattr(sess, "make_request", timeout_and_replace)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, args)
    assert ei.value.code == "action_timeout"
    st = read_state(harness, sid)
    new_gen, new_pid = st["generation"], st["runtime"]["pid"]
    assert new_gen == 3 and new_pid != baseline_pid and pid_alive(new_pid)
    assert st["runtime"]["state"] == "running"
    assert len(evidence_shots(harness, sid)) == shots0

    # 3) forged reply for old generation arrives after replacement gen+1.
    baseline_gen, baseline_pid = new_gen, new_pid
    def old_reply(*a, **kw):
        _replace_gen_via_cli(harness, repo, sid, "g4")
        return ({"ok": True, "reply_id": "req-old", "generation": baseline_gen,
                 "pid": baseline_pid, "frames": 1, "inputs": [], "captures": [],
                 "state": {"label": "stale"}}, "req-old")
    monkeypatch.setattr(sess, "make_request", old_reply)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, args)
    assert ei.value.blocked_by in ("stale_generation", "runtime_mismatch")
    st = read_state(harness, sid)
    new_gen, new_pid = st["generation"], st["runtime"]["pid"]
    assert new_gen == 4 and new_pid != baseline_pid and pid_alive(new_pid)
    assert st["runtime"]["state"] == "running"
    assert len(evidence_shots(harness, sid)) == shots0

    # 4) queued lease for old generation: replacement happens before dispatch;
    # the admitted old lease must refuse stale generation and never reach gen2.
    baseline_gen, baseline_pid = new_gen, new_pid
    real_acquire = sess._acquire_slot
    def acquire_then_replace(ctx_, session_, sdir_, action_, timeout_, **kw):
        lease = real_acquire(ctx_, session_, sdir_, action_, timeout_, **kw)
        _replace_gen_via_cli(harness, repo, sid, "g5")
        return lease
    monkeypatch.setattr(sess, "_acquire_slot", acquire_then_replace)
    monkeypatch.setattr(sess, "make_request",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("dispatched to newer generation")))
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, args)
    assert ei.value.blocked_by in ("stale_generation", "runtime_mismatch")
    st = read_state(harness, sid)
    assert st["generation"] == baseline_gen + 1
    assert st["runtime"]["pid"] != baseline_pid and st["runtime"]["state"] == "running"
    assert pid_alive(st["runtime"]["pid"])
    assert all(r["status"] != "active" for r in read_slots(harness))
    assert len(evidence_shots(harness, sid)) == shots0


def test_web_export_lease_loss_and_heartbeat_zero_rows(harness, monkeypatch):
    import threading
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError

    repo = make_repo(harness["authorized"], "game", {"label.txt": "web"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cfg = _inproc_cfg(monkeypatch, harness)
    ctx = sess.CommandContext(cfg, "check")
    args = SimpleNamespace(session_id=sid, web=True, timeout=None)

    # Heartbeat reports zero rows honestly and does not extend the stale lease.
    lease = ctx.ledger.acquire(
        session_id=sid, generation=1, action="look", timeout=1,
        operation_id=ctx.operation_id,
        cancel_check=lambda: False, formal_check=lambda: {})
    old_exp = lease["lease_expires_at"]
    assert ctx.ledger.release_session_slots(sid, "stopped") == 1
    assert ctx.ledger.heartbeat(lease) is False
    assert lease["lease_expires_at"] == old_exp

    # Slot permanently lost before web export: refuse with zero export effects.
    real_acquire = sess._acquire_slot
    def acquire_then_release(ctx_, session_, sdir_, action_, timeout_, **kw):
        l = real_acquire(ctx_, session_, sdir_, action_, timeout_, **kw)
        ctx_.ledger.release_session_slots(sid, "stopped")
        return l
    monkeypatch.setattr(sess, "_acquire_slot", acquire_then_release)
    web_before = len([r for r in record_lines(harness)
                      if r["kind"] in ("web_export_start", "web_export")])
    with pytest.raises(PreviewError) as ei:
        sess.cmd_check(ctx, args)
    assert ei.value.code == "slot_lost"
    assert not (sd / "evidence" / "web" / "index.html").exists()
    web_after = len([r for r in record_lines(harness)
                     if r["kind"] in ("web_export_start", "web_export")])
    assert web_after == web_before
    assert all(r["status"] != "active" for r in read_slots(harness))

    # Periodic lease loss during exporter polling kills its own child and refuses.
    monkeypatch.setattr(sess, "_acquire_slot", real_acquire)
    set_fake_config(harness, web_export_start_delay_sec=2.0)
    timer_done = threading.Event()
    def drop_lease():
        try:
            from aitelier.dev_preview.slots import SlotLedger
            l2 = SlotLedger(cfg)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not (harness["state"] / "preview-slots.sqlite3").exists():
                    time.sleep(0.02)
                    continue
                if l2.release_session_slots(sid, "stopped") > 0:
                    return
                time.sleep(0.02)
        finally:
            timer_done.set()
    t = threading.Timer(0.15, drop_lease)
    t.start()
    ctx2 = sess.CommandContext(cfg, "check")
    try:
        with pytest.raises(PreviewError) as ei2:
            sess.cmd_check(ctx2, SimpleNamespace(session_id=sid, web=True, timeout=None))
        assert ei2.value.code == "slot_lost"
    finally:
        t.join(timeout=5)
    assert timer_done.is_set()
    assert not (sd / "evidence" / "web" / "index.html").exists()
    assert not any(r["kind"] == "web_export_start" for r in record_lines(harness))
    assert all(r["status"] != "active" for r in read_slots(harness))


def _tree_files(root: Path) -> dict:
    out = {}
    if not root.exists():
        return out
    for q in sorted(root.rglob("*")):
        if q.is_file() and not q.is_symlink():
            out[q.relative_to(root).as_posix()] = hashlib.sha256(q.read_bytes()).hexdigest()
    return out


def test_reload_fault_injection_rolls_back_every_material(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)

    def setup(name, label="old"):
        repo = make_repo(harness["authorized"], name, {"label.txt": label})
        sid, _ = start_session(harness, repo)
        sd = session_dir(harness, sid)
        st0 = read_state(harness, sid)
        base = {
            "repo": repo, "sid": sid, "sd": sd, "st0": st0,
            "pid0": st0["runtime"]["pid"],
            "manifest0": (sd / "manifest.json").read_bytes(),
            "cache_ident0": (sd / "cache" / "identity.json").read_bytes(),
            "cache_assets0": (sd / "cache" / "godot_cache" / "assets.sha").read_bytes(),
            "godot0": _tree_files(sd / "source" / ".godot"),
            "project0": (sd / "source" / "project.godot").read_bytes(),
            "probe0": (sd / "source" / "_aitelier_preview_probe.gd").read_bytes(),
        }
        (repo / "label.txt").write_text(label + "-new")
        return base

    def reload_inproc(sid):
        ctx = sess.CommandContext(cfg, "reload")
        return sess.cmd_reload(ctx, SimpleNamespace(session_id=sid, reuse_cache=False))

    # 1) save_state failure after manifest publication: manifest/gen/cache/godot restored.
    b = setup("f1")
    real_save = sess.save_state
    fail_once = {"v": False}
    def bad_save(sd_, session_):
        if not fail_once["v"]:
            fail_once["v"] = True
            raise OSError("injected save_state failure")
        return real_save(sd_, session_)
    monkeypatch.setattr(sess, "save_state", bad_save)
    with pytest.raises(OSError):
        reload_inproc(b["sid"])
    monkeypatch.setattr(sess, "save_state", real_save)
    sd = b["sd"]
    st = read_state(harness, b["sid"])
    assert st["generation"] == 1
    assert (sd / "source" / "label.txt").read_text() == "old"
    assert (sd / "manifest.json").read_bytes() == b["manifest0"]
    assert (sd / "cache" / "identity.json").read_bytes() == b["cache_ident0"]
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_bytes() == b["cache_assets0"]
    assert _tree_files(sd / "source" / ".godot") == b["godot0"]
    assert st["runtime"]["state"] == "failed"
    assert not st["runtime"].get("pid") and not st["runtime"].get("residual_unconfirmed")
    assert not pid_alive(b["pid0"])
    assert not list((sd / "tmp").glob("reload-*"))

    # 2) cache_new move failure: old cache restored intact, old runtime stopped cleanly.
    b = setup("f2")
    real_move = sess.shutil.move
    def bad_move(src, dst, *a, **kw):
        if str(src).endswith("cache_new"):
            raise OSError("injected cache_new move failure")
        return real_move(src, dst, *a, **kw)
    monkeypatch.setattr(sess.shutil, "move", bad_move)
    with pytest.raises(OSError):
        reload_inproc(b["sid"])
    monkeypatch.setattr(sess.shutil, "move", real_move)
    sd = b["sd"]
    st = read_state(harness, b["sid"])
    assert st["generation"] == 1
    assert (sd / "cache" / "identity.json").read_bytes() == b["cache_ident0"]
    assert (sd / "cache" / "godot_cache" / "assets.sha").read_bytes() == b["cache_assets0"]
    assert (sd / "manifest.json").read_bytes() == b["manifest0"]
    assert (sd / "source" / "label.txt").read_text() == "old"
    assert _tree_files(sd / "source" / ".godot") == b["godot0"]
    assert st["runtime"]["state"] == "failed" and not pid_alive(b["pid0"])

    # 3) probe install failure after sync but before old .godot move:
    # old runtime stays alive and old .godot is never removed/moved.
    b = setup("f3")
    real_probe = sess.install_probe
    def bad_probe(dir_):
        real_probe(dir_)
        if Path(dir_).resolve() == (b["sd"] / "source").resolve():
            raise OSError("injected probe install failure")
    monkeypatch.setattr(sess, "install_probe", bad_probe)
    st_before_bytes = (b["sd"] / "state.json").read_bytes()
    with pytest.raises(OSError):
        reload_inproc(b["sid"])
    monkeypatch.setattr(sess, "install_probe", real_probe)
    sd = b["sd"]
    assert pid_alive(b["pid0"])
    assert (sd / "state.json").read_bytes() == st_before_bytes
    st = read_state(harness, b["sid"])
    assert st["generation"] == 1 and st["runtime"]["state"] == "running"
    assert (sd / "source" / "label.txt").read_text() == "old"
    assert (sd / "source" / "project.godot").read_bytes() == b["project0"]
    assert (sd / "source" / "_aitelier_preview_probe.gd").read_bytes() == b["probe0"]
    assert _tree_files(sd / "source" / ".godot") == b["godot0"]
    assert (sd / "manifest.json").read_bytes() == b["manifest0"]
    assert (sd / "cache" / "identity.json").read_bytes() == b["cache_ident0"]
    assert not list((sd / "tmp").glob("reload-*"))

    # 4) apply_sync failure before mutation never stops old runtime or edits files.
    b = setup("f4")
    real_stop = sess.stop_runtime
    stop_spy = []
    def spy_stop(*a, **kw):
        stop_spy.append(1)
        return real_stop(*a, **kw)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    def bad_apply(*a, **kw):
        raise PreviewError("sync_apply_failed", "injected sync failure",
                           status="failed", blocked_by="source_boundary")
    real_apply = sess.apply_sync
    monkeypatch.setattr(sess, "apply_sync", bad_apply)
    with pytest.raises(PreviewError) as ei:
        reload_inproc(b["sid"])
    monkeypatch.setattr(sess, "stop_runtime", real_stop)
    monkeypatch.setattr(sess, "apply_sync", real_apply)
    assert ei.value.code == "sync_apply_failed"
    assert stop_spy == [] and pid_alive(b["pid0"])
    sd = b["sd"]
    st = read_state(harness, b["sid"])
    assert st["generation"] == 1 and st["runtime"]["state"] == "running"
    assert (sd / "source" / "label.txt").read_text() == "old"
    assert (sd / "manifest.json").read_bytes() == b["manifest0"]
    assert (sd / "source" / "_aitelier_preview_probe.gd").read_bytes() == b["probe0"]
    assert _tree_files(sd / "source" / ".godot") == b["godot0"]
    assert not list((sd / "tmp").glob("reload-*"))

    # 5) restore_snapshot error + new launch failure: rollback errors reported,
    # stage material retained, state records rollback_failed/residual.
    b = setup("f5")
    real_restore = sess.restore_snapshot
    monkeypatch.setattr(sess, "restore_snapshot",
                        lambda backups: ["injected restore failure"])
    real_launch = sess._launch_runtime
    def fail_launch(*a, **kw):
        raise PreviewError("runtime_start_failed", "injected launch failure",
                           status="failed", blocked_by="runtime_absent")
    monkeypatch.setattr(sess, "_launch_runtime", fail_launch)
    with pytest.raises(PreviewError) as ei2:
        reload_inproc(b["sid"])
    monkeypatch.setattr(sess, "restore_snapshot", real_restore)
    monkeypatch.setattr(sess, "_launch_runtime", real_launch)
    err = ei2.value
    assert err.code == "runtime_start_failed"
    assert err.extra.get("rollback_errors") and err.extra.get("rollback_material_preserved") is True
    assert err.needs_reconciliation is True
    sd = b["sd"]
    st = read_state(harness, b["sid"])
    assert st["generation"] == 1
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("rollback_failed") is True
    assert st["runtime"].get("rollback_errors")
    # Old runtime stop and failed replacement cleanup were confirmed; only
    # source reconciliation remains, not a process residual.
    assert not st["runtime"].get("residual_unconfirmed")
    assert not st["runtime"].get("residual_processes")
    assert not st["runtime"].get("residual_records")
    stages = list((sd / "tmp").glob("reload-*"))
    assert stages, "rollback material stage must be preserved"
    assert (sd / "manifest.json").read_bytes() == b["manifest0"]
    # reset for fixture cleanup
    st["runtime"] = {"state": "stopped", "mode": "windowed", "processes": []}
    (sd / "state.json").write_text(json.dumps(st))

    # 6) rollback stopping a newly launched runtime that cannot be confirmed
    # preserves its residual records instead of claiming success.
    b = setup("f6")
    real_save2 = sess.save_state
    fail2 = {"v": False}
    def bad_save2(sd_, session_):
        if not fail2["v"]:
            fail2["v"] = True
            raise OSError("injected post-launch save failure")
        return real_save2(sd_, session_)
    monkeypatch.setattr(sess, "save_state", bad_save2)
    real_stop2 = sess.stop_runtime
    def fake_resid_stop(cfg_, runtime_, reason_="stopped", **kw):
        res = real_stop2(cfg_, runtime_, reason_, **kw)
        if reason_ == "reload_failed":
            rec = {"role": "watcher", "pid": 999998, "pgid": 999998,
                   "status": "unknown", "reason": "injected residual"}
            return {"stopped": False, "residual_processes": [rec],
                    "residual_records": [rec], "residual_groups": [], "killed": False}
        return res
    monkeypatch.setattr(sess, "stop_runtime", fake_resid_stop)
    with pytest.raises(OSError):
        reload_inproc(b["sid"])
    monkeypatch.setattr(sess, "save_state", real_save2)
    monkeypatch.setattr(sess, "stop_runtime", real_stop2)
    sd = b["sd"]
    st = read_state(harness, b["sid"])
    assert st["generation"] == 1
    assert (sd / "source" / "label.txt").read_text() == "old"
    assert (sd / "manifest.json").read_bytes() == b["manifest0"]
    assert (sd / "cache" / "identity.json").read_bytes() == b["cache_ident0"]
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("residual_unconfirmed") is True
    assert any(r.get("pid") == 999998 for r in st["runtime"].get("residual_processes") or [])
    new_residents = [r for r in record_lines(harness) if r["kind"] == "resident"
                     and r.get("env", {}).get("AITELIER_DEV_PREVIEW_GENERATION") == "2"]
    assert new_residents and all(not pid_alive(r["pid"]) for r in new_residents)
    # reset for fixture cleanup
    st["runtime"] = {"state": "stopped", "mode": "windowed", "processes": []}
    (sd / "state.json").write_text(json.dumps(st))


def test_explicit_reparse_completion_and_existing_probe_preserved(harness):
    repo = make_repo(harness["authorized"], "game", {"label.txt": "reparse"})
    sentinel = "extends Node\n# user sentinel __parse_all.gd\n"
    (repo / "__parse_all.gd").write_text(sentinel)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "sentinel")
    sid, _ = start_session(harness, repo)
    cp = cli(harness, "check", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["result"]["compile_ok"] is True
    assert env["result"]["phases"]["explicit_reparse"]["complete"] is True
    assert env["result"]["phases"]["explicit_reparse"]["scripts_total"] >= 2
    assert env["result"]["phases"]["explicit_reparse"]["scripts_loaded"] >= 1
    reparses = [r for r in record_lines(harness) if r["kind"] == "reparse"]
    assert reparses and reparses[-1]["existing_parse_all"] == sentinel
    assert (repo / "__parse_all.gd").read_text() == sentinel
    assert not (repo / "_aitelier_preview_probe.gd").exists()

    for fault in ("no_marker", "exit_1", "killed"):
        set_fake_config(harness, reparse_fault=fault)
        cp = cli(harness, "check", sid)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False, fault
        assert env["result"]["compile_ok"] is False, fault
        assert env["result"]["phases"]["explicit_reparse"]["complete"] is False, fault
        assert env["result"]["phases"]["explicit_reparse"]["scripts_loaded"] == -1, fault
        msgs = " ".join(e.get("msg", "") for e in env["result"]["errors"])
        assert "reparse" in msgs.lower(), (fault, msgs)
        assert any(e.get("kind") == "execution" for e in env["result"]["errors"]), fault
    set_fake_config(harness, reparse_fault=None)
    cp = cli(harness, "check", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["result"]["compile_ok"] is True
    assert (repo / "__parse_all.gd").read_text() == sentinel


def test_stopped_session_not_resurrected_by_formal_and_reload_lock_released(harness):
    # Stopped session: formal demand + parked look must never launch godot.
    repo = make_repo(harness["authorized"], "game", {"label.txt": "stopped"})
    sid, _ = start_session(harness, repo)
    cp = cli(harness, "stop", sid)
    assert cp.returncode == 0
    sd = session_dir(harness, sid)
    st_stopped = (sd / "state.json").read_bytes()
    residents0 = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    formal_insert(harness["owners_db"], "active")
    cp = cli(harness, "look", sid)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "formal_render_owner"
    assert (sd / "state.json").read_bytes() == st_stopped
    assert read_state(harness, sid)["runtime"]["state"] == "stopped"
    assert len([r for r in record_lines(harness) if r["kind"] == "resident"]) == residents0
    formal_clear(harness["owners_db"])
    cp = cli(harness, "look", sid)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["blocked_by"] == "runtime_absent"
    assert read_state(harness, sid)["runtime"]["state"] == "stopped"
    assert len([r for r in record_lines(harness) if r["kind"] == "resident"]) == residents0
    assert (sd / "state.json").read_bytes() == st_stopped

    # Slow import: reload releases the session lock so watcher parks old runtime
    # while staging is still importing; reload then aborts formal with old gen intact.
    repo2 = make_repo(harness["authorized"], "game2", {"label.txt": "yield-old"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    pid0 = read_state(harness, sid2)["runtime"]["pid"]
    residents_before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    (repo2 / "label.txt").write_text("yield-new")
    set_fake_config(harness, import_delay_sec=8.0,
                    import_delay_path_contains="/run/proj")
    reload_proc = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "reload", sid2],
        cwd=str(REPO_ROOT), env={**harness["env"]}, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: any(r["kind"] == "import" and
                               "/run/proj" in (r.get("project") or "")
                               for r in record_lines(harness)), timeout=5)
        t_before = time.monotonic()
        formal_insert(harness["owners_db"], "active")
        wait_until(lambda: read_state(harness, sid2)["runtime"]["state"] == "parked"
                   and not pid_alive(pid0), timeout=7.5)
        park_elapsed = time.monotonic() - t_before
        assert park_elapsed < 7.8, f"watcher was delayed by reload lock ({park_elapsed:.2f}s)"
        out, err = reload_proc.communicate(timeout=30)
    finally:
        if reload_proc.poll() is None:
            reload_proc.kill()
            reload_proc.wait(timeout=5)
    rel = parse_single(subprocess.CompletedProcess(reload_proc.args, reload_proc.returncode,
                                                   out, err))
    assert reload_proc.returncode != 0 and rel["ok"] is False
    assert rel["refusal"]["blocked_by"] == "formal_render_owner"
    assert rel["result"]["generation"] == 1
    st2 = read_state(harness, sid2)
    assert st2["generation"] == 1 and st2["runtime"]["state"] == "parked"
    assert not pid_alive(pid0)
    assert (sd2 / "source" / "label.txt").read_text() == "yield-old"
    assert len([r for r in record_lines(harness) if r["kind"] == "resident"]) == residents_before
    (repo2 / "label.txt").write_text("yield-old")
    formal_clear(harness["owners_db"])
    cp = cli(harness, "look", sid2)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["source"]["generation"] == 1
    assert env["evidence"]["state_snapshot"]["label"] == "yield-old"
    assert (sd2 / "source" / "label.txt").read_text() == "yield-old"


def test_reload_checks_formal_before_launch_and_preserves_old_generation(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    repo = make_repo(harness["authorized"], "game", {"label.txt": "pre"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cfg = _inproc_cfg(monkeypatch, harness)
    st0 = read_state(harness, sid)
    pid0 = st0["runtime"]["pid"]
    manifest0 = (sd / "manifest.json").read_bytes()
    (repo / "label.txt").write_text("pre-new")
    trigger = {"v": False}
    real_move = sess.shutil.move
    def move_watch(src, dst, *a, **kw):
        res = real_move(src, dst, *a, **kw)
        if str(src).endswith("cache_new"):
            trigger["v"] = True
        return res
    monkeypatch.setattr(sess.shutil, "move", move_watch)
    real_formal = sess.check_formal_demand
    def formal_after_cache(cfg_):
        if trigger["v"]:
            return {"formal_demand": True, "blocked_by": "formal_render_owner",
                    "owner_kind": "active", "owner_id": "injected-owner",
                    "blocking_owner_ids": ["injected-owner"]}
        return real_formal(cfg_)
    monkeypatch.setattr(sess, "check_formal_demand", formal_after_cache)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid, reuse_cache=False))
    monkeypatch.setattr(sess.shutil, "move", real_move)
    monkeypatch.setattr(sess, "check_formal_demand", real_formal)
    assert ei.value.blocked_by == "formal_render_owner"
    assert ei.value.extra.get("generation") == 1
    assert ei.value.extra.get("previous_generation_preserved") is True
    st = read_state(harness, sid)
    assert st["generation"] == 1 and st["runtime"]["state"] == "parked"
    assert not pid_alive(pid0)
    assert (sd / "source" / "label.txt").read_text() == "pre"
    assert (sd / "manifest.json").read_bytes() == manifest0
    assert not (sd / "source" / "label.txt").read_text() == "pre-new"
    # No new generation-2 resident was launched.
    assert not [r for r in record_lines(harness) if r["kind"] == "resident"
                and r.get("env", {}).get("AITELIER_DEV_PREVIEW_GENERATION") == "2"]
    (repo / "label.txt").write_text("pre")
    cp = cli(harness, "look", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["source"]["generation"] == 1
    assert env["evidence"]["state_snapshot"]["label"] == "pre"

    # Formal demand arriving just after the new runtime launched is also caught;
    # the new runtime is stopped and old generation restored as parked.
    pid_before2 = read_state(harness, sid)["runtime"]["pid"]
    assert pid_alive(pid_before2)
    (repo / "label.txt").write_text("pre3")
    trigger["v"] = False
    real_launch = sess._launch_runtime
    def launch_then_formal(cfg_, sdir_, sid_, gen, mode):
        res = real_launch(cfg_, sdir_, sid_, gen, mode)
        trigger["v"] = True
        return res
    monkeypatch.setattr(sess, "_launch_runtime", launch_then_formal)
    monkeypatch.setattr(sess, "check_formal_demand", formal_after_cache)
    ctx2 = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_reload(ctx2, SimpleNamespace(session_id=sid, reuse_cache=False))
    monkeypatch.setattr(sess, "_launch_runtime", real_launch)
    monkeypatch.setattr(sess.shutil, "move", real_move)
    monkeypatch.setattr(sess, "check_formal_demand", real_formal)
    assert ei2.value.blocked_by == "formal_render_owner"
    assert ei2.value.extra.get("generation") == 1
    st2 = read_state(harness, sid)
    assert st2["generation"] == 1 and st2["runtime"]["state"] == "parked"
    assert not pid_alive(pid_before2)
    assert (sd / "source" / "label.txt").read_text() == "pre"
    assert (sd / "manifest.json").read_bytes() == manifest0
    gen2_res = [r for r in record_lines(harness) if r["kind"] == "resident"
                and r.get("env", {}).get("AITELIER_DEV_PREVIEW_GENERATION") == "2"]
    assert gen2_res and all(not pid_alive(r["pid"]) for r in gen2_res)
    (repo / "label.txt").write_text("pre")
    cp = cli(harness, "look", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["source"]["generation"] == 1
    assert env["evidence"]["state_snapshot"]["label"] == "pre"


def _png_bytes(width: int = 2, height: int = 2) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d +
                struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))
    return (b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_png_parser_validates_full_structure(harness):
    from aitelier.dev_preview.runtime import parse_png_size_bytes
    valid = _png_bytes(3, 2)
    assert parse_png_size_bytes(valid) == (3, 2)
    # 33-byte signature+IHDR only with invalid CRC
    ihdr = valid[8:33]
    bad33 = valid[:8] + ihdr[:-4] + b"\xde\xad\xbe\xef"
    assert len(bad33) == 33 and parse_png_size_bytes(bad33) is None
    # valid 33-byte IHDR but no IDAT/IEND
    assert parse_png_size_bytes(valid[:33]) is None
    # CRC failure on IDAT
    idat_at = valid.index(b"IDAT")
    broken = bytearray(valid)
    broken[idat_at - 5] ^= 0xff
    assert parse_png_size_bytes(bytes(broken)) is None
    # missing IEND
    assert parse_png_size_bytes(valid[:-12]) is None
    # trailing bytes after IEND
    assert parse_png_size_bytes(valid + b"x") is None
    # bad zlib payload
    raw_bad = (b"\x89PNG\r\n\x1a\n" +
               struct.pack(">I", 13) + b"IHDR" +
               struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0) +
               struct.pack(">I", zlib.crc32(b"IHDR" + struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)) & 0xffffffff) +
               struct.pack(">I", 4) + b"IDAT" + b"\x00\x00\x00\x00" +
               struct.pack(">I", zlib.crc32(b"IDAT" + b"\x00\x00\x00\x00") & 0xffffffff) +
               struct.pack(">I", 0) + b"IEND" +
               struct.pack(">I", zlib.crc32(b"IEND") & 0xffffffff))
    assert parse_png_size_bytes(raw_bad) is None
    # wrong decompressed row size
    narrow = (b"\x89PNG\r\n\x1a\n" +
              struct.pack(">I", 13) + b"IHDR" +
              struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0) +
              struct.pack(">I", zlib.crc32(b"IHDR" + struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)) & 0xffffffff) +
              struct.pack(">I", len(zlib.compress(b"\x00"))) + b"IDAT" + zlib.compress(b"\x00") +
              struct.pack(">I", zlib.crc32(b"IDAT" + zlib.compress(b"\x00")) & 0xffffffff) +
              struct.pack(">I", 0) + b"IEND" +
              struct.pack(">I", zlib.crc32(b"IEND") & 0xffffffff))
    assert parse_png_size_bytes(narrow) is None


def test_runtime_readiness_health_xvfb_timeout_and_unavailable_boot(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError

    # Explicit ready signal must match pid+generation and be parseable; failures
    # clean up every spawned process and never claim success.
    for fault in ("wrong_pid", "wrong_generation", "bad_json", "none"):
        set_fake_config(harness, ready_fault=fault)
        repo = make_repo(harness["authorized"], f"rd-{fault}", {"label.txt": fault})
        before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
        cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
                 "--worktree", str(repo),
                 env_override={"AITELIER_DEV_PREVIEW_START_WAIT_SEC": "0.25"})
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False, (fault, env)
        assert env["refusal"]["code"] == "runtime_start_failed", fault
        assert env["refusal"]["blocked_by"] == "runtime_absent", fault
        residents = [r for r in record_lines(harness) if r["kind"] == "resident"][before:]
        assert residents and all(not pid_alive(r["pid"]) for r in residents), fault
        sid = env["identity"]["session_id"]
        st = read_state(harness, sid)
        assert st["runtime"]["state"] == "failed", fault
        assert not st["runtime"].get("residual_unconfirmed"), fault
        assert st["runtime"].get("processes") == [], fault
    set_fake_config(harness, ready_fault=None)

    # Exited watcher right after launch is detected and runtime cleaned up.
    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "watcher-exited", {"label.txt": "we"})
    real_start_watcher = sess.start_watcher
    def die_after_start(cfg_, sdir_, sid_):
        rec = real_start_watcher(cfg_, sdir_, sid_)
        try:
            os.kill(rec["pid"], signal.SIGKILL)
        except OSError:
            pass
        deadline = time.monotonic() + 2
        while pid_alive(rec["pid"]) and time.monotonic() < deadline:
            time.sleep(0.01)
        return rec
    monkeypatch.setattr(sess, "start_watcher", die_after_start)
    before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_start(ctx, args)
    monkeypatch.setattr(sess, "start_watcher", real_start_watcher)
    assert ei.value.code == "runtime_start_failed"
    residents = [r for r in record_lines(harness) if r["kind"] == "resident"][before:]
    assert residents and all(not pid_alive(r["pid"]) for r in residents)
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert not st["runtime"].get("residual_unconfirmed")

    # Slow Xvfb that never creates its readiness socket: timeout refuses, engine
    # is never launched, and the display helper is cleaned up.
    pidfile = harness["root"] / "slow-xvfb.pid"
    slow = harness["root"] / "slow-xvfb"
    slow.write_text("#!/usr/bin/env python3\nimport os, time\n"
                    f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
                    "time.sleep(60)\n")
    slow.chmod(0o755)
    repo = make_repo(harness["authorized"], "slow-xvfb", {"label.txt": "slow"})
    before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo), env_override={
                 "AITELIER_DEV_PREVIEW_XVFB_BIN": str(slow),
                 "AITELIER_DEV_PREVIEW_DISPLAY_READY_SEC": "0.2",
                 "AITELIER_DEV_PREVIEW_START_WAIT_SEC": "1"})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "runtime_start_failed"
    assert len([r for r in record_lines(harness) if r["kind"] == "resident"]) == before
    assert pidfile.is_file() and not pid_alive(int(pidfile.read_text()))
    st = read_state(harness, env["identity"]["session_id"])
    assert st["runtime"]["state"] == "failed"
    assert not st["runtime"].get("residual_unconfirmed")

    # Unavailable boot identity: verification cannot confirm, residual records
    # are preserved and cleanup never falsely reports success.
    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "no-boot", {"label.txt": "nb"})
    xrec_before = len(record_lines(harness, "xvfb"))
    real_boot = rt.boot_id
    monkeypatch.setattr(rt, "boot_id", lambda: "")
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    try:
        with pytest.raises(PreviewError) as ei2:
            sess.cmd_start(ctx, args)
        assert ei2.value.code == "runtime_start_failed"
        assert ei2.value.needs_reconciliation is True
        assert ei2.value.extra.get("residual_records")
        sid = ctx.session["session_id"]
        st = read_state(harness, sid)
        assert st["runtime"]["state"] == "failed"
        assert st["runtime"].get("residual_unconfirmed") is True
        assert st["runtime"].get("residual_records") or st["runtime"].get("residual_processes")
    finally:
        monkeypatch.setattr(rt, "boot_id", real_boot)
        for x in record_lines(harness, "xvfb")[xrec_before:]:
            pid = x.get("pid")
            if isinstance(pid, int) and pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        sid = ctx.session["session_id"]
        st = read_state(harness, sid)
        st["runtime"] = {"state": "stopped", "mode": "windowed", "processes": []}
        (session_dir(harness, sid) / "state.json").write_text(json.dumps(st))

    # Health truthfully reports externally killed runtime as unverified/not live.
    repo = make_repo(harness["authorized"], "health-dead", {"label.txt": "hd"})
    sid, env = start_session(harness, repo)
    st = read_state(harness, sid)
    godot_pid = st["runtime"]["pid"]
    os.kill(godot_pid, signal.SIGKILL)
    deadline = time.monotonic() + 3
    while pid_alive(godot_pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    cp = cli(harness, "health", "--session", sid)
    h = parse_single(cp)
    assert cp.returncode == 0
    assert h["runtime"]["verified"] is False
    assert h["result"]["sessions"][0]["runtime_live"] is False
    assert h["result"]["sessions"][0]["runtime_verified"] is False
    cp = cli(harness, "health")
    h2 = parse_single(cp)
    recs = [r for r in h2["result"]["sessions"] if r["session_id"] == sid]
    assert recs and recs[0]["runtime_live"] is False


def test_filesystem_boundaries_templates_cache_hardlinks_and_logs(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)

    # Source hardlinks are refused before any state/session effect.
    repo = make_repo(harness["authorized"], "hardlink", {"label.txt": "hl"})
    os.link(repo / "label.txt", repo / "hardlink-copy.txt")
    cp = cli(harness, "start", "--project", "project-a", "--attempt", "attempt-a",
             "--worktree", str(repo))
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["blocked_by"] == "symlink_refused"
    assert not harness["state"].exists()
    (repo / "hardlink-copy.txt").unlink()

    # Web templates are copied into private HOME read-only; shared writable
    # template directory is never symlinked or modified.
    shared = harness["templates"]
    (shared / "version.txt").chmod(0o644)
    shared_before = tree_snapshot(shared)
    shared_mtime = shared.stat().st_mtime_ns
    (shared / "version.txt").chmod(0o666)
    home = harness["root"] / "tpl-private-home"
    target = rt.prepare_web_templates(cfg, home)
    assert target == str(home / ".local" / "share" / "godot" / "export_templates")
    tp = Path(target)
    assert tp.is_dir() and not tp.is_symlink()
    assert not (home / ".local" / "share" / "godot" / "export_templates").is_symlink()
    assert (tp / "version.txt").read_text() == "4.7.2.stable"
    assert stat.S_IMODE((tp / "version.txt").stat().st_mode) & 0o222 == 0
    assert stat.S_IMODE(tp.stat().st_mode) & 0o222 == 0
    assert (shared / "version.txt").read_text() == "4.7.2.stable"
    assert stat.S_IMODE((shared / "version.txt").stat().st_mode) == 0o666
    assert shared.stat().st_mtime_ns == shared_mtime
    # Source templates symlink ref is not followed.
    symlink_tpl = harness["root"] / "symlink-templates"
    os.symlink(str(shared), str(symlink_tpl))
    cfg2 = _inproc_cfg(monkeypatch, harness,
                       AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR=str(symlink_tpl))
    assert rt.prepare_web_templates(cfg2, harness["root"] / "tpl-home-2") is None
    rt._unseal_and_remove(tp.parent)
    (shared / "version.txt").chmod(0o644)
    assert tree_snapshot(shared) == shared_before

    # Cache cleanup never follows symlinks or chmods external targets.
    ext = harness["root"] / "external-secret-cache.txt"
    ext.write_text("EXTERNAL_CACHE_SECRET")
    ext.chmod(0o644)
    ext_mode = stat.S_IMODE(ext.stat().st_mode)
    cache_sym = harness["root"] / "cache-with-symlink"
    cache_sym.mkdir()
    (cache_sym / "regular").write_text("regular")
    (cache_sym / "regular").chmod(0o444)
    os.symlink(str(ext), str(cache_sym / "external-link"))
    rt._unseal_and_remove(cache_sym)
    assert not cache_sym.exists()
    assert ext.read_text() == "EXTERNAL_CACHE_SECRET"
    assert stat.S_IMODE(ext.stat().st_mode) == ext_mode

    cache_src = harness["root"] / "cache-src-symlink"
    cache_src.mkdir()
    (cache_src / "data.bin").write_bytes(b"data")
    os.symlink(str(ext), str(cache_src / "leak-link"))
    cache_dst = harness["root"] / "cache-dst"
    with pytest.raises(PreviewError) as ei:
        rt._copy_cache_tree(cache_src, cache_dst)
    assert ei.value.code == "cache_invalid"
    assert not cache_dst.exists()
    assert ext.read_text() == "EXTERNAL_CACHE_SECRET"
    assert stat.S_IMODE(ext.stat().st_mode) == ext_mode

    # Log lookup never follows symlinked file or symlinked logs ancestor.
    sdir = harness["root"] / "log-sdir"
    (sdir / "logs").mkdir(parents=True)
    os.symlink(str(ext), str(sdir / "logs" / "stdout.log"))
    entries = sess._log_entries(sdir, cfg, "all", 1024)
    assert "EXTERNAL_CACHE_SECRET" not in json.dumps(entries)
    for e in entries:
        assert e["bytes"] == 0 and e["tail"] == "" and e["sha256"] is None
    assert stat.S_IMODE(ext.stat().st_mode) == ext_mode
    sdir2 = harness["root"] / "log-sdir-ancestor"
    extdir = harness["root"] / "external-logs"
    extdir.mkdir()
    (extdir / "stdout.log").write_text("EXTERNAL_ANCESTOR_SECRET")
    extdir_log = extdir / "stdout.log"
    os.symlink(str(extdir), str(sdir2 / "logs")) if False else None
    sdir2.mkdir()
    os.symlink(str(extdir), str(sdir2 / "logs"))
    entries2 = sess._log_entries(sdir2, cfg, "all", 1024)
    assert "EXTERNAL_ANCESTOR_SECRET" not in json.dumps(entries2)
    assert all(e["bytes"] == 0 for e in entries2)

    # Log metadata size/sha/tail all derive from one snapshot even under growth.
    sdir3 = harness["root"] / "log-grow"
    (sdir3 / "logs").mkdir(parents=True)
    log_path = sdir3 / "logs" / "stdout.log"
    log_path.write_bytes(b"abc")
    real_read = os.read
    grown = {"v": False}
    def growing_read(fd, n):
        chunk = real_read(fd, n)
        if not grown["v"]:
            grown["v"] = True
            with log_path.open("ab") as fh:
                fh.write(b"de")
        return chunk
    monkeypatch.setattr(sess.os, "read", growing_read)
    try:
        grown_entries = sess._log_entries(sdir3, cfg, "stdout", 10)
    finally:
        monkeypatch.setattr(sess.os, "read", real_read)
    ge = grown_entries[0]
    full = log_path.read_bytes()
    assert ge["bytes"] == len(full) == 5
    assert ge["sha256"] == hashlib.sha256(full).hexdigest()
    assert ge["tail"] == full.decode()
    assert ge["tail_sha256"] == hashlib.sha256(full).hexdigest()


def test_timeout_bounds_lease_prevalidation_and_web_timeout(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError

    # Invalid nan/inf timeouts and huge leases refuse before any state/ledger effects.
    cases = [
        ("AITELIER_DEV_PREVIEW_WEB_TIMEOUT_SEC", "nan"),
        ("AITELIER_DEV_PREVIEW_WEB_TIMEOUT_SEC", "inf"),
        ("AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC", "inf"),
        ("AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC", "nan"),
        ("AITELIER_PREVIEW_LEASE_SEC", "1e15"),
        ("AITELIER_PREVIEW_LEASE_SEC", "nan"),
        ("AITELIER_PREVIEW_LEASE_SEC", "0"),
        ("AITELIER_PREVIEW_QUEUE_WAIT_SEC", "1e99"),
        ("AITELIER_PREVIEW_QUEUE_WAIT_SEC", "nan"),
        ("AITELIER_DEV_PREVIEW_STOP_WAIT_SEC", "inf"),
    ]
    for i, (key, val) in enumerate(cases):
        fresh = harness["root"] / f"cfg-state-{i}"
        cp = cli(harness, "health", env_override={
            "AITELIER_DEV_PREVIEW_STATE_ROOT": str(fresh), key: val})
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False, (key, val)
        assert env["refusal"]["code"] == "config_invalid", (key, val, env["refusal"])
        assert env["refusal"]["blocked_by"] == "not_authorized"
        assert not fresh.exists(), (key, val)

    # Direct SlotLedger with an out-of-bounds lease refuses before creating DB/fence.
    base = harness["root"] / "invalid-ledger"
    fake_cfg = SimpleNamespace(
        slots=1, lease_sec=1e15, queue_max=4, queue_wait_sec=10,
        heartbeat_sec=1, worker_id="worker-1",
        ledger_path=base / "preview-slots.sqlite3",
        fence_path=base / "slots.lock", state_root=base)
    from aitelier.dev_preview.slots import SlotLedger
    with pytest.raises(PreviewError) as ei:
        SlotLedger(fake_cfg).acquire(
            session_id="dp_" + "0" * 16, generation=1, action="look", timeout=1,
            cancel_check=lambda: False, formal_check=lambda: {})
    assert ei.value.code == "config_invalid"
    assert not base.exists()

    # CLI --timeout rejects nan/inf boundedly.
    repo = make_repo(harness["authorized"], "timeouts", {"label.txt": "to"})
    sid, _ = start_session(harness, repo)
    for raw in ("nan", "inf", "-inf", "4000"):
        cp = cli(harness, "look", sid, "--timeout", raw)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False and env["refusal"]["code"] == "invalid_argument"
        assert len(cp.stdout.encode()) <= 16384

    # Bounded finite Web timeout kills only its export child promptly.
    set_fake_config(harness, web_export_delay_sec=20.0)
    t0 = time.monotonic()
    cp = cli(harness, "check", sid, "--web",
             env_override={"AITELIER_DEV_PREVIEW_WEB_TIMEOUT_SEC": "0.2"})
    elapsed = time.monotonic() - t0
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "web_export_timeout"
    assert elapsed < 12.0
    assert not (session_dir(harness, sid) / "evidence" / "web" / "index.html").exists()
    starts = [r for r in record_lines(harness) if r["kind"] == "web_export_start"]
    assert starts and all(not pid_alive(r["pid"]) for r in starts)
    assert all(r["status"] != "active" for r in read_slots(harness))


def test_cli_exact_stdout_bound_and_invalid_utf8_argv(harness):
    from aitelier.dev_preview.envelope import base_envelope, envelope_line_bytes
    from types import SimpleNamespace

    # Exact contract: stdout bytes INCLUDING trailing newline <= 16384.
    env_long = dict(harness["env"])
    env_long["AITELIER_DEV_PREVIEW_OWNER"] = "O" * 15549
    env_long["AITELIER_DEV_PREVIEW_WORKER_ID"] = "W" * 15549
    cp = subprocess.run(
        [sys.executable, "-m", "aitelier.dev_preview", "unknown-command"],
        cwd=str(REPO_ROOT), env=env_long, capture_output=True, timeout=30)
    assert cp.returncode != 0 and cp.stdout
    assert len(cp.stdout) <= 16384, len(cp.stdout)
    assert cp.stdout.endswith(b"\n") and cp.stdout.count(b"\n") == 1
    cp.stdout = cp.stdout.decode("ascii")
    env = parse_single(cp)
    assert env["ok"] is False and env["refusal"]["code"] == "invalid_argument"
    cp2 = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_OWNER": "O" * 15549})
    assert cp2.returncode == 0
    parse_single(cp2)

    # Non-UTF8 argv produces bounded valid ASCII JSON, never UnicodeEncodeError.
    bad = subprocess.run(
        [os.fsencode(sys.executable), b"-m", b"aitelier.dev_preview",
         b"\xff\xfebad-argv"],
        cwd=str(REPO_ROOT), env=harness["env"], capture_output=True, timeout=30)
    assert bad.returncode != 0
    assert bad.stdout and len(bad.stdout) <= 16384
    assert bad.stdout.endswith(b"\n")
    text = bad.stdout.decode("ascii")
    assert text.count("\n") == 1
    envb = json.loads(text)
    assert envb["schema"] == "dev-preview-session/v0"
    assert envb["ok"] is False and envb["refusal"]["code"] == "invalid_argument"
    assert "UnicodeEncodeError" not in bad.stderr.decode("utf-8", "replace")

    # Synthetic envelope line bound.
    fake = SimpleNamespace(
        owner="O" * 15549, worker_id="W" * 15549, attempt_id="A",
        project_id="P", log_tail_bytes=4096)
    env_syn = base_envelope(fake, "x" * 500, "op", status="refused", ok=False)
    line = envelope_line_bytes(env_syn)
    assert len(line) <= 16384 and line.endswith(b"\n")
    assert json.loads(line.decode("ascii"))["schema"] == "dev-preview-session/v0"


def test_gl_device_reads_only_current_stderr_tail(harness):
    repo = make_repo(harness["authorized"], "gl", {"label.txt": "gl1"})
    set_fake_config(harness, gl_device="llvmpipe")
    sid, env1 = start_session(harness, repo)
    cp = cli(harness, "look", sid)
    l1 = parse_single(cp)
    assert cp.returncode == 0 and l1["runtime"]["render_gl_device"] == "llvmpipe"
    sd = session_dir(harness, sid)
    assert "Using Device: llvmpipe" in (sd / "logs" / "stderr.log").read_text()

    # Reload with no new device line: old log line must not be reported stale.
    set_fake_config(harness, gl_device="")
    (repo / "label.txt").write_text("gl2")
    cp = cli(harness, "reload", sid)
    rel = parse_single(cp)
    assert cp.returncode == 0 and rel["runtime"]["render_gl_device"] is None
    assert read_state(harness, sid)["runtime"]["render_gl_device"] is None
    assert "Using Device: llvmpipe" in (sd / "logs" / "stderr.log").read_text()

    # New device is taken from the latest launch's stderr, not the first match.
    set_fake_config(harness, gl_device="device-new")
    (repo / "label.txt").write_text("gl3")
    cp = cli(harness, "reload", sid)
    rel2 = parse_single(cp)
    assert cp.returncode == 0 and rel2["runtime"]["render_gl_device"] == "device-new"
    cp = cli(harness, "look", sid)
    l3 = parse_single(cp)
    assert cp.returncode == 0 and l3["runtime"]["render_gl_device"] == "device-new"
    text = (sd / "logs" / "stderr.log").read_text()
    assert "Using Device: device-new" in text and "Using Device: llvmpipe" in text


def test_git_invocation_uses_minimal_allowlisted_environment(harness, monkeypatch):
    from aitelier.dev_preview import source as src
    cfg = _inproc_cfg(monkeypatch, harness)
    monkeypatch.setenv("ANOTHER_SECRET_TOKEN", "super-secret-value")
    repo = make_repo(harness["authorized"], "gitenv", {"label.txt": "ge"})
    seen = []
    real_run = src.subprocess.run
    def spy_run(*a, **kw):
        seen.append(dict(kw.get("env") or {}))
        return real_run(*a, **kw)
    monkeypatch.setattr(src.subprocess, "run", spy_run)
    manifest = src.build_manifest(repo, "include-nonignored", cfg)
    assert manifest.entries
    assert seen, "git was never invoked"
    allowed = {"PATH", "LC_ALL", "LANG", "GIT_OPTIONAL_LOCKS",
               "GIT_TERMINAL_PROMPT", "GIT_CONFIG_NOSYSTEM"}
    for env in seen:
        assert set(env) <= allowed, set(env)
        assert "AITELIER_TEST_SECRET_TOKEN" not in env
        assert "ANOTHER_SECRET_TOKEN" not in env
        assert "super-secret-value" not in json.dumps(env)


def test_signal_requires_live_leader_and_process_group_residual_reconciles(monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import runtime as rt
    cfg = SimpleNamespace(stop_wait_sec=0.05, godot_bin="godot",
                          xvfb_bin="Xvfb")
    procs = [{"role": "godot", "pid": 4001, "pgid": 4001,
              "boot_id": "b", "process_start_ticks": "10"}]
    statuses = [{"status": "live", "reason": ""}]
    calls = {"killpg": [], "kill": []}
    monkeypatch.setattr(rt.os, "killpg", lambda pgid, sig: calls["killpg"].append((pgid, sig)))
    monkeypatch.setattr(rt.os, "kill", lambda pid, sig: calls["kill"].append((pid, sig)))
    real_verify = rt.verify_process_record
    # Initial verification was live, but immediate revalidation says gone (PID reuse).
    monkeypatch.setattr(rt, "verify_process_record",
                        lambda *a, **kw: {"status": "gone", "reason": "pid reused"})
    killed = rt._signal_authorized(cfg, procs, statuses, {4001},
                                   signal.SIGTERM, Path("/tmp"),
                                   "dp_" + "0" * 16, None)
    assert killed is False
    assert calls["killpg"] == [] and calls["kill"] == []
    # Still-live leader at signalling time is authorized.
    monkeypatch.setattr(rt, "verify_process_record",
                        lambda *a, **kw: {"status": "live", "reason": ""})
    killed2 = rt._signal_authorized(cfg, procs, statuses, {4001},
                                    signal.SIGTERM, Path("/tmp"),
                                    "dp_" + "0" * 16, None)
    assert killed2 is True and calls["killpg"] == [(4001, signal.SIGTERM)]

    # Synthetic process_group residual: live members -> unknown; empty -> gone.
    monkeypatch.setattr(rt, "verify_process_record", real_verify)
    rec = {"role": "process_group", "pid": 4001, "pgid": 4001,
           "boot_id": boot_id(), "process_start_ticks": None,
           "status": "unknown", "reason": "group descendants remain"}
    monkeypatch.setattr(rt, "_proc_group_members", lambda pgid: [55555])
    v_live = rt.verify_process_record(rec, cfg, Path("/tmp"), "sid")
    assert v_live["status"] == "unknown"
    res_still = rt.stop_runtime(cfg, {"state": "failed", "processes": [rec]},
                                "stopped", session_dir=Path("/tmp"),
                                session_id="sid")
    assert res_still["stopped"] is False and res_still["residual_groups"]
    # Subsequent stop after descendants exit succeeds and clears reconciliation.
    monkeypatch.setattr(rt, "_proc_group_members", lambda pgid: [])
    assert rt.verify_process_record(rec, cfg, Path("/tmp"), "sid")["status"] == "gone"
    failed_rt = rt.apply_stop_result({"state": "running", "processes": []},
                                     res_still, "stopped", "failed")
    assert rt.has_residual_records(failed_rt) is True
    res_done = rt.stop_runtime(cfg, failed_rt, "stopped",
                               session_dir=Path("/tmp"), session_id="sid")
    assert res_done["stopped"] is True and res_done["residual_records"] == []
    cleared = rt.apply_stop_result(failed_rt, res_done, "stopped", "stopped")
    assert cleared["state"] == "stopped" and not rt.has_residual_records(cleared)


def test_startup_and_parked_save_state_failure_cleanup(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError
    cfg = _inproc_cfg(monkeypatch, harness)
    real_save = sess.save_state
    real_stop = sess.stop_runtime
    stop_calls = []
    def spy_stop(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append((reason_, [p.get("pid") for p in runtime_.get("processes", [])]))
        return real_stop(cfg_, runtime_, reason_, **kw)
    fail = {"n": 0}
    def fail_running_save(sdir_, session_):
        if session_.get("runtime", {}).get("state") == "running" and fail["n"] == 0:
            fail["n"] += 1
            raise OSError("injected startup state save failure")
        return real_save(sdir_, session_)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    monkeypatch.setattr(sess, "save_state", fail_running_save)
    repo = make_repo(harness["authorized"], "start-save-fail", {"label.txt": "ss"})
    before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_start(ctx, args)
    assert ei.value.code == "state_save_failed"
    assert stop_calls and stop_calls[0][0] == "state_save_failed"
    pids = stop_calls[0][1]
    assert len(pids) >= 2 and all(not pid_alive(p) for p in pids)
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")
    assert len([r for r in record_lines(harness) if r["kind"] == "resident"
                and r.get("env", {}).get("AITELIER_DEV_PREVIEW_GENERATION") == "1"]) >= before

    # Parked restore then save_state failure: cleanup spawned runtime/watcher.
    monkeypatch.setattr(sess, "save_state", real_save)
    repo2 = make_repo(harness["authorized"], "park-save-fail", {"label.txt": "ps"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    formal_insert(harness["owners_db"], "active")
    wait_until(lambda: read_state(harness, sid2)["runtime"]["state"] == "parked", timeout=8)
    formal_clear(harness["owners_db"])
    stop_calls.clear()
    fail["n"] = 0
    residents_before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    monkeypatch.setattr(sess, "save_state", fail_running_save)
    ctx2 = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_look(ctx2, SimpleNamespace(session_id=sid2, timeout=None))
    monkeypatch.setattr(sess, "save_state", real_save)
    assert ei2.value.code == "state_save_failed"
    assert stop_calls and stop_calls[0][0] == "state_save_failed"
    assert all(not pid_alive(p) for p in stop_calls[0][1])
    new_res = [r for r in record_lines(harness) if r["kind"] == "resident"][residents_before:]
    assert new_res and all(not pid_alive(r["pid"]) for r in new_res)
    st2 = read_state(harness, sid2)
    assert st2["runtime"].get("processes") == []
    assert not st2["runtime"].get("residual_unconfirmed")
    assert st2["generation"] == 1
    assert not list((sd2 / "evidence").glob("*.png"))


def test_reload_launch_exception_residuals_persist_and_reconcile(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError
    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "launch-resid", {"label.txt": "old"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    (repo / "label.txt").write_text("new")
    fake_rec = {"role": "godot", "pid": 999997, "pgid": 999997,
                "boot_id": boot_id(), "process_start_ticks": "1",
                "status": "unknown", "reason": "injected unconfirmed candidate"}
    def fail_launch(*a, **kw):
        raise PreviewError("runtime_start_failed", "injected candidate launch with residual",
                           status="failed", blocked_by="runtime_absent",
                           needs_reconciliation=True,
                           extra={"residual_processes": [fake_rec],
                                  "residual_records": [fake_rec]})
    monkeypatch.setattr(sess, "_launch_runtime", fail_launch)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid, reuse_cache=False))
    err = ei.value
    assert err.code == "runtime_start_failed" and err.needs_reconciliation is True
    assert err.extra.get("residual_records")
    assert err.extra.get("previous_generation_preserved") is False
    st = read_state(harness, sid)
    assert st["generation"] == 1
    assert (sd / "source" / "label.txt").read_text() == "old"
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("residual_unconfirmed") is True
    assert any(r.get("pid") == 999997 for r in st["runtime"].get("processes") or [])
    assert any(r.get("pid") == 999997 for r in st["runtime"].get("residual_records") or [])
    assert not pid_alive(old_pid)
    (repo / "label.txt").write_text("old")
    cp = cli(harness, "look", sid)
    refused = parse_single(cp)
    assert cp.returncode != 0
    assert refused["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    # reset for fixture cleanup
    st["runtime"] = {"state": "stopped", "mode": "windowed", "processes": []}
    (sd / "state.json").write_text(json.dumps(st))


def test_apply_sync_partial_rollback_and_reload_never_claim_preserved(harness, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import source as src
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.envelope import sha256_bytes as _sha

    # Direct apply_sync: A updates, B update fails, restoring A fails.
    src_root = tmp_path / "src"
    stage_root = tmp_path / "stage"
    (src_root).mkdir(); (stage_root).mkdir()
    (src_root / "a.txt").write_bytes(b"old-a")
    (src_root / "b.txt").write_bytes(b"old-b")
    (stage_root / "a.txt").write_bytes(b"new-a")
    (stage_root / "b.txt").write_bytes(b"new-b")
    def ent(name, data):
        return {"path": name, "kind": "file", "sha256": _sha(data), "mode": 0o100644}
    old_entries = [ent("a.txt", b"old-a"), ent("b.txt", b"old-b")]
    new_entries = [ent("a.txt", b"new-a"), ent("b.txt", b"new-b")]
    real_write = src._apply_write
    def faulty_write(path, data, mode):
        if path.name == "b.txt" and data == b"new-b":
            raise OSError("injected B update failure")
        if path.name == "a.txt" and data == b"old-a":
            raise OSError("injected A restore failure")
        return real_write(path, data, mode)
    monkeypatch.setattr(src, "_apply_write", faulty_write)
    backups: list = []
    with pytest.raises(PreviewError) as ei:
        src.apply_sync(src_root, old_entries, new_entries, stage_root,
                       backups_out=backups)
    assert ei.value.code == "sync_apply_failed"
    assert getattr(ei.value, "partial_apply", False) is True
    assert ei.value.needs_reconciliation is True
    assert ei.value.extra.get("rollback_errors")
    assert ei.value.extra.get("previous_generation_preserved") is False
    assert len(backups) == 2, "backups must be retained on rollback errors"
    assert (src_root / "a.txt").read_bytes() == b"new-a"
    assert (src_root / "b.txt").read_bytes() == b"old-b"
    # Caller-level restore from retained backups succeeds once fault clears.
    monkeypatch.setattr(src, "_apply_write", real_write)
    assert src.restore_snapshot(backups) == []
    assert (src_root / "a.txt").read_bytes() == b"old-a"
    assert (src_root / "b.txt").read_bytes() == b"old-b"

    # Reload fault injection: mixed source under failed rollback must not claim
    # previous generation preserved; retain stage material and mark rollback_failed.
    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "sync-mixed",
                     {"a.txt": "old-a", "b.txt": "old-b"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    manifest0 = (sd / "manifest.json").read_bytes()
    (repo / "a.txt").write_text("new-a")
    (repo / "b.txt").write_text("new-b")
    monkeypatch.setattr(src, "_apply_write", faulty_write)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid, reuse_cache=False))
    monkeypatch.setattr(src, "_apply_write", real_write)
    err = ei2.value
    assert err.code == "sync_apply_failed"
    assert err.needs_reconciliation is True
    assert err.extra.get("previous_generation_preserved") is False
    assert err.extra.get("rollback_material_preserved") is True
    assert err.extra.get("rollback_errors")
    assert err.extra.get("apply_rollback_errors")
    # Source really is mixed (A new, B old): never claim old gen intact.
    assert (sd / "source" / "a.txt").read_text() == "new-a"
    assert (sd / "source" / "b.txt").read_text() == "old-b"
    assert (sd / "manifest.json").read_bytes() == manifest0
    stages = list((sd / "tmp").glob("reload-*"))
    assert stages and any(p.is_dir() for p in stages)
    st = read_state(harness, sid)
    assert st["generation"] == 1
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("rollback_failed") is True
    assert st["runtime"].get("residual_unconfirmed") is True
    assert st["runtime"].get("rollback_errors")
    assert pid_alive(old_pid)
    (repo / "a.txt").write_text("old-a")
    (repo / "b.txt").write_text("old-b")
    cp = cli(harness, "look", sid)
    refused = parse_single(cp)
    assert cp.returncode != 0
    assert refused["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    cp = cli(harness, "stop", sid)
    stop_env = parse_single(cp)
    assert cp.returncode == 0 and stop_env["ok"] is True
    st_stopped = read_state(harness, sid)
    assert st_stopped["runtime"]["state"] == "stopped"
    assert st_stopped["generation"] == 1
    marker = st_stopped.get("rollback_reconciliation")
    assert marker, "stop must not clear the durable rollback marker"
    mat = Path(marker["rollback_material"]) / "rollback_material"
    assert (mat / "backups.json").is_file()
    assert list(mat.glob("backup-*.bin"))
    residents_after_stop = len([r for r in record_lines(harness)
                                if r["kind"] == "resident"])
    # Reviewer probe: stop cleared runtime residual, worktree is reverted old,
    # yet session source is still mixed.  Reload must refuse; no launch.
    cp = cli(harness, "reload", sid)
    blocked = parse_single(cp)
    assert cp.returncode != 0 and blocked["ok"] is False
    assert blocked["refusal"]["code"] == "source_reconciliation_required"
    assert blocked["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    assert blocked["refusal"]["needs_reconciliation"] is True
    assert blocked["result"].get("rollback_material_preserved") is True
    assert blocked["result"].get("source_mismatches")
    assert read_state(harness, sid)["generation"] == 1
    assert (sd / "source" / "a.txt").read_text() == "new-a"
    assert (sd / "source" / "b.txt").read_text() == "old-b"
    assert not pid_alive(old_pid)
    assert len([r for r in record_lines(harness) if r["kind"] == "resident"]) == \
        residents_after_stop
    assert read_state(harness, sid).get("rollback_reconciliation")
    # Restoring the exact old source from durable rollback material permits a
    # fresh reload and clears the marker.
    meta = json.loads((mat / "backups.json").read_text())
    restored_any = False
    for entry in meta["backups"]:
        if entry.get("had_prev") and entry.get("file"):
            Path(entry["dest"]).write_bytes((mat / entry["file"]).read_bytes())
            restored_any = True
    assert restored_any
    cp = cli(harness, "reload", sid)
    restored_env = parse_single(cp)
    assert cp.returncode == 0 and restored_env["ok"] is True
    assert restored_env["result"]["restarted"] is True
    assert (sd / "source" / "a.txt").read_text() == "old-a"
    assert (sd / "source" / "b.txt").read_text() == "old-b"
    st_ok = read_state(harness, sid)
    assert "rollback_reconciliation" not in st_ok
    assert st_ok["runtime"]["state"] == "running"


def test_expired_lease_cannot_renew_complete_and_heartbeat_bound(harness, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError, load_config
    from aitelier.dev_preview.slots import SlotLedger, _validate_lease_bounds

    base_cfg = _inproc_cfg(monkeypatch, harness)
    clock = {"t": 100.0}
    monkeypatch.setattr(slots_mod.time, "time", lambda: clock["t"])

    def new_ledger(name):
        d = harness["root"] / name
        cfg = replace(base_cfg, state_root=d, lease_sec=10.0, heartbeat_sec=2.0,
                      slots=1, queue_wait_sec=1.0)
        return cfg, SlotLedger(cfg)

    def rows_of(cfg):
        conn = sqlite3.connect(cfg.ledger_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM slots")]
        finally:
            conn.close()

    sid = "dp_" + "1" * 16
    # lease_owned enforces expiry and transitions a live external holder to owner_lost.
    cfg1, led1 = new_ledger("exp-own")
    lease1 = led1.acquire(session_id=sid, generation=1, action="look", timeout=1,
                          cancel_check=lambda: False, formal_check=lambda: {})
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        conn = sqlite3.connect(cfg1.ledger_path)
        conn.execute(
            "UPDATE slots SET pid=?, boot_id=?, process_start_ticks=?",
            (sleeper.pid, boot_id(), proc_start_ticks(sleeper.pid)))
        conn.commit(); conn.close()
        clock["t"] = 120.0
        assert led1.lease_owned(lease1) is False
        row1 = rows_of(cfg1)[0]
        assert row1["status"] == "owner_lost"
        assert row1["reason"] == "lease_expired_owner_live"
        assert pid_alive(sleeper.pid)
    finally:
        sleeper.kill(); sleeper.wait(timeout=5)
    with pytest.raises(PreviewError) as ei:
        led1.acquire(session_id=sid, generation=1, action="look", timeout=1,
                     cancel_check=lambda: False, formal_check=lambda: {})
    assert ei.value.blocked_by == "owner_lost_requires_reconciliation"
    assert ei.value.needs_reconciliation is True

    # heartbeat cannot renew an expired row; row becomes owner_lost.
    clock["t"] = 100.0
    cfg2, led2 = new_ledger("exp-hb")
    lease2 = led2.acquire(session_id=sid, generation=1, action="look", timeout=1,
                          cancel_check=lambda: False, formal_check=lambda: {})
    old_exp = lease2["lease_expires_at"]
    clock["t"] = 120.0
    assert led2.heartbeat(lease2) is False
    assert lease2["lease_expires_at"] == old_exp
    row2 = rows_of(cfg2)[0]
    assert row2["status"] == "owner_lost"
    assert row2["reason"] in ("lease_expired_owner_live",
                              "lease_expired_owner_unknown")
    with pytest.raises(PreviewError) as ei2:
        led2.acquire(session_id=sid, generation=1, action="look", timeout=1,
                     cancel_check=lambda: False, formal_check=lambda: {})
    assert ei2.value.blocked_by == "owner_lost_requires_reconciliation"

    # release after expiry never marks completed; unknown holder requires reconciliation.
    clock["t"] = 100.0
    cfg3, led3 = new_ledger("exp-rel")
    lease3 = led3.acquire(session_id=sid, generation=1, action="look", timeout=1,
                          cancel_check=lambda: False, formal_check=lambda: {})
    conn = sqlite3.connect(cfg3.ledger_path)
    conn.execute("UPDATE slots SET boot_id='foreign-boot-id'")
    conn.commit(); conn.close()
    clock["t"] = 120.0
    led3.release(lease3, "completed")
    row3 = rows_of(cfg3)[0]
    assert row3["status"] == "owner_lost"
    assert row3["reason"] == "lease_expired_owner_unknown"
    assert row3["reason"] != "completed"
    with pytest.raises(PreviewError) as ei3:
        led3.acquire(session_id=sid, generation=1, action="look", timeout=1,
                     cancel_check=lambda: False, formal_check=lambda: {})
    assert ei3.value.needs_reconciliation is True

    # heartbeat interval must be strictly less than lease (config + validator).
    fresh = harness["root"] / "cfg-hb-eq-state"
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(fresh),
        "AITELIER_PREVIEW_LEASE_SEC": "5",
        "AITELIER_PREVIEW_HEARTBEAT_SEC": "5"})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert not fresh.exists()
    with pytest.raises(PreviewError) as ei4:
        _validate_lease_bounds(SimpleNamespace(lease_sec=5.0, heartbeat_sec=5.0, slots=1))
    assert ei4.value.code == "config_invalid"
    cfg_tiny = _inproc_cfg(monkeypatch, harness,
                           AITELIER_PREVIEW_LEASE_SEC="0.3",
                           AITELIER_PREVIEW_HEARTBEAT_SEC=None)
    assert 0 < cfg_tiny.heartbeat_sec < cfg_tiny.lease_sec


def test_observation_completion_rechecks_liveness_cancel_lease_and_binding(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError
    cfg = _inproc_cfg(monkeypatch, harness)
    real_collect = sess._collect_captures

    # 1) Runtime dies after capture validation: no success, no evidence left.
    repo = make_repo(harness["authorized"], "obs-dead", {"label.txt": "dead"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    pid = read_state(harness, sid)["runtime"]["pid"]
    shots_before = len(evidence_shots(harness, sid))
    def collect_then_die(*a, **kw):
        shots = real_collect(*a, **kw)
        os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 2
        while pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        return shots
    monkeypatch.setattr(sess, "_collect_captures", collect_then_die)
    ctx = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    monkeypatch.setattr(sess, "_collect_captures", real_collect)
    assert ei.value.code == "runtime_absent"
    assert len(evidence_shots(harness, sid)) == shots_before
    st = read_state(harness, sid)
    assert st["runtime"]["state"] in ("stopped", "failed")
    assert not pid_alive(pid)
    assert all(r["status"] != "active" for r in read_slots(harness))

    # 2) Cancellation arrives after reply before evidence commit: cancelled, runtime stopped.
    repo2 = make_repo(harness["authorized"], "obs-cancel", {"label.txt": "cancel"})
    sid2, _ = start_session(harness, repo2)
    pid2 = read_state(harness, sid2)["runtime"]["pid"]
    shots2_before = len(evidence_shots(harness, sid2))
    ctx2 = sess.CommandContext(cfg, "look")
    token = slots_mod.CancelToken()
    ctx2.cancel = token
    def collect_then_cancel(*a, **kw):
        shots = real_collect(*a, **kw)
        token._event.set()
        return shots
    monkeypatch.setattr(sess, "_collect_captures", collect_then_cancel)
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_look(ctx2, SimpleNamespace(session_id=sid2, timeout=None))
    monkeypatch.setattr(sess, "_collect_captures", real_collect)
    assert ei2.value.code == "cancelled" and ei2.value.exit_code == 130
    assert len(evidence_shots(harness, sid2)) == shots2_before
    assert not pid_alive(pid2)
    assert read_state(harness, sid2)["runtime"]["state"] == "stopped"
    assert all(r["status"] != "active" for r in read_slots(harness))

    # 3) Lease lost during capture collection: refusal slot_lost, no evidence kept.
    repo3 = make_repo(harness["authorized"], "obs-lease", {"label.txt": "lease"})
    sid3, _ = start_session(harness, repo3)
    pid3 = read_state(harness, sid3)["runtime"]["pid"]
    shots3_before = len(evidence_shots(harness, sid3))
    ctx3 = sess.CommandContext(cfg, "look")
    def collect_then_lose_lease(*a, **kw):
        shots = real_collect(*a, **kw)
        assert ctx3.ledger.release_session_slots(sid3, "injected-loss") == 1
        return shots
    monkeypatch.setattr(sess, "_collect_captures", collect_then_lose_lease)
    with pytest.raises(PreviewError) as ei3:
        sess.cmd_look(ctx3, SimpleNamespace(session_id=sid3, timeout=None))
    monkeypatch.setattr(sess, "_collect_captures", real_collect)
    assert ei3.value.code == "slot_lost"
    assert len(evidence_shots(harness, sid3)) == shots3_before
    assert pid_alive(pid3)
    assert read_state(harness, sid3)["runtime"]["state"] == "running"
    assert all(r["status"] != "active" for r in read_slots(harness))

    # 4) Envelope guard: runtime dies after observation returns, before envelope.
    repo4 = make_repo(harness["authorized"], "obs-envelope", {"label.txt": "env"})
    sid4, _ = start_session(harness, repo4)
    pid4 = read_state(harness, sid4)["runtime"]["pid"]
    shots4_before = len(evidence_shots(harness, sid4))
    real_run_obs = sess._run_observation
    def run_then_die(*a, **kw):
        reply, lease, shots = real_run_obs(*a, **kw)
        os.kill(pid4, signal.SIGKILL)
        deadline = time.monotonic() + 2
        while pid_alive(pid4) and time.monotonic() < deadline:
            time.sleep(0.01)
        return reply, lease, shots
    monkeypatch.setattr(sess, "_run_observation", run_then_die)
    ctx4 = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei4:
        sess.cmd_look(ctx4, SimpleNamespace(session_id=sid4, timeout=None))
    monkeypatch.setattr(sess, "_run_observation", real_run_obs)
    assert ei4.value.code == "runtime_absent"
    assert len(evidence_shots(harness, sid4)) == shots4_before

    # 5) Manifest binding: validated gen1/m1 then concurrent reload gen2/m2
    # arrives after the pre-lock manifest validation; observation must refuse.
    repo5 = make_repo(harness["authorized"], "obs-bind", {"label.txt": "bind-old"})
    sid5, _ = start_session(harness, repo5)
    shots5_before = len(evidence_shots(harness, sid5))
    real_ensure = sess._ensure_runtime_for_observation
    def ensure_then_reload(ctx_, session_, sdir_, manifest_):
        out = real_ensure(ctx_, session_, sdir_, manifest_)
        (repo5 / "label.txt").write_text("bind-new")
        cp = cli(harness, "reload", sid5)
        env = parse_single(cp)
        assert cp.returncode == 0 and env["source"]["generation"] == 2
        return out
    monkeypatch.setattr(sess, "_ensure_runtime_for_observation", ensure_then_reload)
    ctx5 = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei5:
        sess.cmd_look(ctx5, SimpleNamespace(session_id=sid5, timeout=None))
    monkeypatch.setattr(sess, "_ensure_runtime_for_observation", real_ensure)
    assert ei5.value.blocked_by == "stale_generation"
    assert len(evidence_shots(harness, sid5)) == shots5_before
    st5 = read_state(harness, sid5)
    assert st5["generation"] == 2 and st5["runtime"]["state"] == "running"
    assert pid_alive(st5["runtime"]["pid"])


def test_reload_aborts_on_concurrent_stop_and_detects_cache_watcher_conflict(harness, monkeypatch):
    from aitelier.dev_preview import runtime as rt
    # 1) Concurrent successful stop during unlocked reload staging must abort.
    repo = make_repo(harness["authorized"], "stop-stage", {"label.txt": "stop-old"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    residents_before = len([r for r in record_lines(harness) if r["kind"] == "resident"])
    (repo / "label.txt").write_text("stop-new")
    set_fake_config(harness, import_delay_sec=1.5,
                    import_delay_path_contains="/run/proj")
    reload_proc = subprocess.Popen(
        [sys.executable, "-m", "aitelier.dev_preview", "reload", sid],
        cwd=str(REPO_ROOT), env={**harness["env"]}, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        wait_until(lambda: any(r["kind"] == "import" and
                               "/run/proj" in (r.get("project") or "")
                               for r in record_lines(harness)), timeout=5)
        cp = cli(harness, "stop", sid)
        stopped = parse_single(cp)
        assert cp.returncode == 0 and stopped["result"]["stopped"] is True
        assert not pid_alive(old_pid)
        assert read_state(harness, sid)["runtime"]["state"] == "stopped"
        out, err = reload_proc.communicate(timeout=20)
    finally:
        if reload_proc.poll() is None:
            reload_proc.kill(); reload_proc.wait(timeout=5)
    rel = parse_single(subprocess.CompletedProcess(reload_proc.args,
                                                   reload_proc.returncode, out, err))
    assert reload_proc.returncode != 0 and rel["ok"] is False
    assert rel["refusal"]["blocked_by"] == "stale_generation"
    st = read_state(harness, sid)
    assert st["generation"] == 1 and st["runtime"]["state"] == "stopped"
    assert not st["runtime"].get("processes") and st["runtime"].get("pid") is None
    assert (sd / "source" / "label.txt").read_text() == "stop-old"
    assert len([r for r in record_lines(harness) if r["kind"] == "resident"]) == residents_before
    set_fake_config(harness, import_delay_sec=0.0, import_delay_path_contains=None)

    # 2) Unchanged reload must verify on-disk cache identity and watcher liveness.
    repo2 = make_repo(harness["authorized"], "unchanged-conflict", {"label.txt": "same"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    st2 = read_state(harness, sid2)
    old_pid2 = st2["runtime"]["pid"]
    watcher = next(p for p in st2["runtime"]["processes"] if p["role"] == "watcher")
    os.kill(watcher["pid"], signal.SIGKILL)
    deadline = time.monotonic() + 3
    while pid_alive(watcher["pid"]) and time.monotonic() < deadline:
        time.sleep(0.01)
    ident_path = sd2 / "cache" / "identity.json"
    ident = json.loads(ident_path.read_text())
    ident["cache_key"] = "0" * 64
    ident_path.write_text(json.dumps(ident))
    cp = cli(harness, "reload", sid2)
    rel2 = parse_single(cp)
    assert cp.returncode == 0 and rel2["ok"] is True, rel2.get("refusal")
    assert rel2["result"]["changed"] is False
    assert rel2["result"]["restarted"] is True
    cache = rel2["result"]["cache"]
    assert cache["reused"] is False and cache["fresh_import"] is True
    st2b = read_state(harness, sid2)
    assert st2b["generation"] == 1
    assert st2b["runtime"]["pid"] != old_pid2 and pid_alive(st2b["runtime"]["pid"])
    new_watcher = next(p for p in st2b["runtime"]["processes"] if p["role"] == "watcher")
    assert pid_alive(new_watcher["pid"]) and new_watcher["pid"] != watcher["pid"]
    assert json.loads(ident_path.read_text())["cache_key"] != "0" * 64
    cp = cli(harness, "health", "--session", sid2)
    h = parse_single(cp)["result"]["sessions"][0]
    assert h["runtime_live"] is True and h["watcher_live"] is True


def test_filesystem_no_follow_layout_control_logs_and_hardlink_cleanup(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError
    cfg = _inproc_cfg(monkeypatch, harness)

    # create_session_layout rejects symlinked layout components and symlinked session root.
    base = harness["root"] / "layout-sym"
    ext = harness["root"] / "layout-external"
    ext.mkdir()
    (ext / "secret.txt").write_text("EXTERNAL")
    ext.chmod(0o755)
    ext_mode = stat.S_IMODE(ext.stat().st_mode)
    sdir = base / "real-session"
    sdir.mkdir(parents=True)
    os.symlink(str(ext), str(sdir / "logs"))
    with pytest.raises(PreviewError) as ei:
        rt.create_session_layout(sdir)
    assert ei.value.code == "session_layout_invalid"
    assert stat.S_IMODE(ext.stat().st_mode) == ext_mode
    assert (ext / "secret.txt").read_text() == "EXTERNAL"
    (sdir / "logs").unlink()
    link_session = base / "link-session"
    os.symlink(str(ext), str(link_session))
    with pytest.raises(PreviewError) as ei2:
        rt.create_session_layout(link_session)
    assert ei2.value.code == "session_layout_invalid"
    assert stat.S_IMODE(ext.stat().st_mode) == ext_mode
    # Control dir symlink: direct cleanup refuses and external contents survive.
    ctrl = base / "ctrl-session"
    rt.create_session_layout(ctrl)
    (ctrl / "tmp" / "control").rmdir()
    ext_ctrl = harness["root"] / "external-control"
    ext_ctrl.mkdir()
    (ext_ctrl / "keep.txt").write_text("KEEP")
    os.symlink(str(ext_ctrl), str(ctrl / "tmp" / "control"))
    with pytest.raises(OSError):
        rt._clean_control_dir(ctrl / "tmp" / "control")
    assert (ext_ctrl / "keep.txt").read_text() == "KEEP"
    with pytest.raises(PreviewError):
        rt.create_session_layout(ctrl)

    # Log append refuses symlinked log file and symlinked logs dir; external unchanged.
    log_sdir = base / "log-session"
    rt.create_session_layout(log_sdir)
    ext_log = harness["root"] / "external-log.txt"
    ext_log.write_text("ORIGINAL-LOG")
    ext_log.chmod(0o644)
    ext_log_mode = stat.S_IMODE(ext_log.stat().st_mode)
    os.symlink(str(ext_log), str(log_sdir / "logs" / "stdout.log"))
    with pytest.raises(OSError):
        rt._open_log_append(log_sdir, "stdout.log")
    assert ext_log.read_text() == "ORIGINAL-LOG"
    assert stat.S_IMODE(ext_log.stat().st_mode) == ext_log_mode
    # Real start_runtime with a symlinked stdout.log leaves external target intact,
    # refuses runtime_start_failed and cleans spawned Xvfb.
    (log_sdir / "source" / "project.godot").write_text("config_version=5\n")
    xrec_before = len(record_lines(harness, "xvfb"))
    with pytest.raises(PreviewError) as ei3:
        rt.start_runtime(cfg, log_sdir, "dp_" + "2" * 16, 1, "windowed")
    assert ei3.value.code == "runtime_start_failed"
    assert ext_log.read_text() == "ORIGINAL-LOG"
    assert stat.S_IMODE(ext_log.stat().st_mode) == ext_log_mode
    for x in record_lines(harness, "xvfb")[xrec_before:]:
        if isinstance(x.get("pid"), int):
            assert not pid_alive(x["pid"])
    # logs directory symlink refused too.
    shutil.rmtree(log_sdir / "logs")
    ext_logs = harness["root"] / "external-logs-dir"
    ext_logs.mkdir()
    (ext_logs / "stdout.log").write_text("EXT-LOGS")
    os.symlink(str(ext_logs), str(log_sdir / "logs"))
    with pytest.raises(OSError):
        rt._open_log_append(log_sdir, "stdout.log")
    assert (ext_logs / "stdout.log").read_text() == "EXT-LOGS"

    # _unseal_and_remove never chmods a hard-linked external inode.
    hl_root = harness["root"] / "hardlink-clean"
    hl_root.mkdir()
    shared = harness["root"] / "shared-inode.txt"
    shared.write_text("SHARED")
    shared.chmod(0o644)
    os.link(shared, hl_root / "linked")
    (hl_root / "other.txt").write_text("other")
    rt._unseal_and_remove(hl_root)
    assert not hl_root.exists()
    assert shared.exists() and shared.read_text() == "SHARED"
    assert stat.S_IMODE(shared.stat().st_mode) == 0o644


def test_png_rejects_invalid_scanline_filters_and_bounds_inflation():
    from aitelier.dev_preview.runtime import parse_png_size_bytes
    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d +
                struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))
    def png_with_filters(filters):
        # 1x1 RGB, bit depth 8: row is filter byte + 3 pixel bytes.
        raw = b"".join(bytes([f]) + b"\x01\x02\x03" for f in filters)
        return (b"\x89PNG\r\n\x1a\n" +
                chunk(b"IHDR", struct.pack(">IIBBBBB", 1, len(filters), 8, 2, 0, 0, 0)) +
                chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    for good in (0, 1, 2, 3, 4):
        assert parse_png_size_bytes(png_with_filters([good])) == (1, 1), good
    for bad in (5, 6, 127, 255):
        assert parse_png_size_bytes(png_with_filters([bad])) is None, bad
    # Second scanline filter invalid must also reject multi-row images.
    assert parse_png_size_bytes(png_with_filters([0, 5])) is None
    assert parse_png_size_bytes(png_with_filters([4, 0])) == (1, 2)
    # Compression bomb: valid small image dimensions but massively expanding
    # stream must reject promptly with bounded inflation (no huge allocation).
    bomb = (b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(b"\x00" * 5_000_000)) + chunk(b"IEND", b""))
    t0 = time.monotonic()
    assert parse_png_size_bytes(bomb) is None
    assert time.monotonic() - t0 < 2.0
    # Indexed/bit-depth validation: 16-bit indexed is never legal; color type 3
    # requires a valid PLTE palette before IDAT.
    def indexed_png(bit_depth, palette=None, raw=b"\x00\x00"):
        ihdr = struct.pack(">IIBBBBB", 1, 1, bit_depth, 3, 0, 0, 0)
        body = chunk(b"IHDR", ihdr)
        if palette is not None:
            body += chunk(b"PLTE", palette)
        body += chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
        return b"\x89PNG\r\n\x1a\n" + body
    assert parse_png_size_bytes(indexed_png(16)) is None
    assert parse_png_size_bytes(indexed_png(16, b"\x00\x00\x00")) is None
    assert parse_png_size_bytes(indexed_png(8)) is None
    assert parse_png_size_bytes(indexed_png(8, b"\x00\x00")) is None
    assert parse_png_size_bytes(indexed_png(8, b"\x00\x00\x00")) == (1, 1)
    assert parse_png_size_bytes(indexed_png(8, b"\x00" * 771)) is None
    # A palette entry count beyond 2**bit_depth is invalid for indexed PNG.
    assert parse_png_size_bytes(indexed_png(1, b"\x00" * 9)) is None


def test_formal_path_validation_negative_queue_wait_and_heartbeat_bound(harness, monkeypatch):
    from aitelier.dev_preview.config import PreviewError
    # '/' for formal ledger or deployment lock refuses with bounded JSON, no effects.
    for key in ("AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB",
                "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK"):
        fresh = harness["root"] / ("formal-path-" + key.rsplit("_", 1)[-1])
        cp = cli(harness, "health", env_override={
            "AITELIER_DEV_PREVIEW_STATE_ROOT": str(fresh),
            key: "/"})
        assert cp.stdout and cp.stdout.endswith("\n")
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["code"] == "config_invalid"
        assert env["refusal"]["blocked_by"] == "not_authorized"
        assert not fresh.exists()
    # Default-derived lock from '/' formal ledger with NO explicit lock env must
    # still produce a bounded JSON refusal (never ValueError/empty stdout).
    fresh = harness["root"] / "formal-path-default-lock"
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(fresh),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": "/",
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": None,
        "GODOT_DEPLOYMENT_LOCK": None})
    assert cp.stdout and cp.stdout.endswith("\n")
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "config_invalid"
    assert env["refusal"]["blocked_by"] == "not_authorized"
    assert "ValueError" not in cp.stderr
    assert not fresh.exists()
    # Negative queue wait normalizes to 0 (no queue), not configuration refusal.
    repo = make_repo(harness["authorized"], "neg-wait", {"label.txt": "nw"})
    sid, _ = start_session(harness, repo)
    cp_init = cli(harness, "look", sid)
    assert cp_init.returncode == 0
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        now = time.time()
        write_slot(harness, slot_id=1, status="active", owner_id="dp-slot-sleeper",
                   worker_id="worker-1", session_id="dp_" + "9" * 16,
                   pid=sleeper.pid, boot_id=boot_id(),
                   process_start_ticks=proc_start_ticks(sleeper.pid),
                   lease_expires_at=now + 60, heartbeat_at=now,
                   generation=1, reason=None, operation_id="op-sleeper",
                   action="look", started_at=now, ended_at=None)
        cp = cli(harness, "look", sid, env_override={
            "AITELIER_PREVIEW_QUEUE_WAIT_SEC": "-5"})
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["code"] == "slot_busy"
        assert env["refusal"]["blocked_by"] == "preview_render_slot"
        assert env["refusal"]["queue_allowed"] is False
        assert pid_alive(sleeper.pid)
    finally:
        sleeper.kill(); sleeper.wait(timeout=5)
    cfg_neg = _inproc_cfg(monkeypatch, harness,
                          AITELIER_PREVIEW_QUEUE_WAIT_SEC="-7")
    assert cfg_neg.queue_wait_sec == 0.0
    cfg_hb = _inproc_cfg(monkeypatch, harness,
                         AITELIER_PREVIEW_LEASE_SEC="5",
                         AITELIER_PREVIEW_HEARTBEAT_SEC="4.999")
    assert 0 < cfg_hb.heartbeat_sec < cfg_hb.lease_sec
    with pytest.raises(PreviewError) as eihb:
        _inproc_cfg(monkeypatch, harness,
                    AITELIER_PREVIEW_LEASE_SEC="5",
                    AITELIER_PREVIEW_HEARTBEAT_SEC="5")
    assert eihb.value.code == "config_invalid"
    # equal heartbeat/lease refused through CLI too
    fresh = harness["root"] / "hb-eq"
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(fresh),
        "AITELIER_PREVIEW_LEASE_SEC": "5",
        "AITELIER_PREVIEW_HEARTBEAT_SEC": "5"})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert not fresh.exists()


def test_symlink_ancestor_cleanup_and_predictable_temp_links_never_follow(
        harness, monkeypatch, tmp_path):
    from aitelier.dev_preview import envelope as envmod
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview import source as src
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    sdir = tmp_path / "sess"
    sdir.mkdir()
    foreign = tmp_path / "foreign-tree"
    (foreign / "sub").mkdir(parents=True)
    (foreign / "keep.txt").write_text("FOREIGN-KEEP")
    (foreign / "sub" / "nested.txt").write_text("FOREIGN-NESTED")
    before = tree_snapshot(foreign)
    os.symlink(str(foreign), str(sdir / "evidence"))

    calls: list[tuple[str, str]] = []
    real_chmod, real_unlink, real_rmdir = os.chmod, os.unlink, os.rmdir
    def _record(kind, orig):
        def wrapped(path, *a, **kw):
            calls.append((kind, str(path)))
            return orig(path, *a, **kw)
        return wrapped
    monkeypatch.setattr(rt.os, "chmod", _record("chmod", real_chmod))
    monkeypatch.setattr(rt.os, "unlink", _record("unlink", real_unlink))
    monkeypatch.setattr(rt.os, "rmdir", _record("rmdir", real_rmdir))

    with pytest.raises(PreviewError) as ei:
        rt.run_web_export(cfg, sdir, tmp_path / "proj", tmp_path / "stage")
    assert ei.value.code == "path_boundary_refused"
    assert ei.value.blocked_by == "source_boundary"
    assert not [c for c in calls if c[1].startswith(str(foreign))]
    assert tree_snapshot(foreign) == before
    assert os.path.islink(sdir / "evidence")

    calls.clear()
    with pytest.raises(PreviewError) as ei2:
        rt._unseal_and_remove(sdir / "evidence" / "web")
    assert ei2.value.code == "path_boundary_refused"
    assert not [c for c in calls if c[1].startswith(str(foreign))]
    assert tree_snapshot(foreign) == before
    # Restore recording wrappers before exercising temp-file helpers.
    monkeypatch.setattr(rt.os, "chmod", real_chmod)
    monkeypatch.setattr(rt.os, "unlink", real_unlink)
    monkeypatch.setattr(rt.os, "rmdir", real_rmdir)

    # Predictable legacy temp filename symlinks are never followed.
    ext = tmp_path / "external-env-target.txt"
    ext.write_text("EXTERNAL-ENV")
    ext.chmod(0o644)
    ext_mode = stat.S_IMODE(ext.stat().st_mode)
    target = tmp_path / "private-env.dat"
    old_pred = target.with_name(target.name + f".tmp.{os.getpid()}")
    os.symlink(str(ext), str(old_pred))
    envmod.write_private_file(target, b"PRIVATE-ENV")
    assert target.read_bytes() == b"PRIVATE-ENV"
    assert ext.read_text() == "EXTERNAL-ENV"
    assert stat.S_IMODE(ext.stat().st_mode) == ext_mode

    ext2 = tmp_path / "external-src-target.txt"
    ext2.write_text("EXTERNAL-SRC")
    ext2.chmod(0o644)
    ext2_mode = stat.S_IMODE(ext2.stat().st_mode)
    target2 = tmp_path / "sync.dat"
    old_pred2 = target2.with_name(target2.name + f".tmp.{os.getpid()}")
    os.symlink(str(ext2), str(old_pred2))
    src._apply_write(target2, b"PRIVATE-SRC", 0o600)
    assert target2.read_bytes() == b"PRIVATE-SRC"
    assert ext2.read_text() == "EXTERNAL-SRC"
    assert stat.S_IMODE(ext2.stat().st_mode) == ext2_mode

    # Even a pre-existing symlink at the exact (fixed) random temp name is
    # refused via O_EXCL|O_NOFOLLOW rather than written through.
    real_token = envmod.secrets.token_hex
    monkeypatch.setattr(envmod.secrets, "token_hex", lambda n: "a" * (2 * n))
    ext3 = tmp_path / "external-collide.txt"
    ext3.write_text("EXTERNAL-COLLIDE")
    collide_target = tmp_path / "collide.dat"
    collide_tmp = collide_target.with_name(
        f".{collide_target.name}.tmp." + "a" * 24)
    os.symlink(str(ext3), str(collide_tmp))
    with pytest.raises(OSError):
        envmod.write_private_file(collide_target, b"NOPE")
    assert not collide_target.exists()
    assert ext3.read_text() == "EXTERNAL-COLLIDE"

    tmpd = tmp_path / "web-tmp"
    tmpd.mkdir()
    monkeypatch.setattr(rt.secrets, "token_hex", lambda n: "b" * (2 * n))
    ext4 = tmp_path / "external-web.txt"
    ext4.write_text("EXTERNAL-WEB")
    web_tmp = tmpd / ("web-export-out-" + "b" * 32)
    os.symlink(str(ext4), str(web_tmp))
    with pytest.raises(OSError):
        rt._open_exclusive_temp(tmpd, "web-export-out")
    assert ext4.read_text() == "EXTERNAL-WEB"
    monkeypatch.setattr(envmod.secrets, "token_hex", real_token)
    path, handle = rt._open_exclusive_temp(tmpd, "web-export-out")
    try:
        handle.write(b"ok")
        handle.flush()
    finally:
        handle.close()
    assert path.parent == tmpd and path.name.startswith("web-export-out-")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.unlink()


def test_formal_park_stops_live_failed_session_and_watcher_does_not_skip_it(
        harness, monkeypatch):
    from aitelier.dev_preview import session as sess
    cfg = _inproc_cfg(monkeypatch, harness)
    formal = {"formal_demand": True, "blocked_by": "formal_render_owner",
              "owner_kind": "active", "owner_id": "formal-owner-1",
              "detail": "active formal render owner"}
    repo = make_repo(harness["authorized"], "park-failed", {"label.txt": "pf"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    st = read_state(harness, sid)
    pids = [p["pid"] for p in st["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    # Simulate a failed rollback state that retained the still-live runtime.
    st["runtime"]["state"] = "failed"
    st["runtime"]["reason"] = "reload_rollback_failed"
    (sd / "state.json").write_text(json.dumps(st))
    stop_calls = []
    real_stop = sess.stop_runtime
    def spy_stop(*a, **kw):
        stop_calls.append(a[0] if a else kw.get("runtime"))
        return real_stop(*a, **kw)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    ledger = sess.SlotLedger(cfg)
    session = read_state(harness, sid)
    sess.park_session(cfg, ledger, session, sd, formal)
    assert stop_calls, "formal parking must stop live processes of a failed session"
    assert all(not pid_alive(p) for p in pids)
    st_after = read_state(harness, sid)
    assert st_after["runtime"]["state"] == "failed"
    assert st_after["runtime"]["processes"] == []
    assert st_after["runtime"]["residual_processes"] == []
    assert not st_after["runtime"].get("residual_unconfirmed")
    # Empty failed session is not rewritten and causes no stop call.
    bytes_before = (sd / "state.json").read_bytes()
    calls_before = len(stop_calls)
    res2 = sess.park_session(cfg, ledger,
                             json.loads(bytes_before.decode()),
                             sd, formal)
    assert len(stop_calls) == calls_before
    assert res2.get("state_unchanged") is True
    assert (sd / "state.json").read_bytes() == bytes_before

    # Watcher must also stop a failed session's moved processes on formal demand.
    repo2 = make_repo(harness["authorized"], "watch-failed", {"label.txt": "wf"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    st2 = read_state(harness, sid2)
    old_pids = [p["pid"] for p in st2["runtime"]["processes"]]
    assert old_pids and all(pid_alive(p) for p in old_pids)
    st2["runtime"]["state"] = "failed"
    st2["runtime"]["reason"] = "reload_rollback_failed"
    (sd2 / "state.json").write_text(json.dumps(st2))
    formal_insert(harness["owners_db"], "active", owner_id="formal-watch-1")
    try:
        wait_until(lambda: all(not pid_alive(p) for p in old_pids), timeout=15.0)
        def _settled():
            s = read_state(harness, sid2)
            rt = s.get("runtime") or {}
            return (rt.get("state") == "failed" and
                    not rt.get("processes") and
                    not rt.get("residual_processes") and
                    not rt.get("residual_records"))
        wait_until(_settled, timeout=15.0)
        st2_after = read_state(harness, sid2)
        assert st2_after["runtime"]["state"] == "failed"
        assert st2_after["runtime"]["processes"] == []
        assert st2_after["runtime"]["residual_processes"] == []
        assert not st2_after["runtime"].get("residual_unconfirmed")
    finally:
        formal_clear(harness["owners_db"])


def test_lease_time_sampled_inside_fence_and_bulk_expiry_settlement(harness, monkeypatch):
    from dataclasses import replace
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.slots import SlotLedger

    base = _inproc_cfg(monkeypatch, harness)
    clock = {"t": 100.0}
    monkeypatch.setattr(slots_mod.time, "time", lambda: clock["t"])

    def new_ledger(name):
        cfg = replace(base, state_root=harness["root"] / name, lease_sec=10.0,
                      heartbeat_sec=2.0, slots=1, queue_wait_sec=1.0,
                      slot_poll_sec=0.02)
        return cfg, SlotLedger(cfg)

    def rows_of(cfg):
        conn = sqlite3.connect(cfg.ledger_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM slots")]
        finally:
            conn.close()

    def acquire(ledger, sid):
        return ledger.acquire(session_id=sid, generation=1, action="look",
                              timeout=5, cancel_check=lambda: False,
                              formal_check=lambda: {"formal_demand": False})

    def advancing(ledger, target):
        orig = ledger._fence
        class _Adv:
            def __enter__(self):
                clock["t"] = target
                self.cm = orig()
                return self.cm.__enter__()
            def __exit__(self, *exc):
                return self.cm.__exit__(*exc)
        return lambda: _Adv()

    # acquire samples now inside the fence too.
    cfg0, led0 = new_ledger("lease-acq-inside")
    clock["t"] = 100.0
    orig_fence0 = led0._fence
    class _AdvAcq:
        def __enter__(self):
            clock["t"] = 105.0
            self.cm = orig_fence0()
            return self.cm.__enter__()
        def __exit__(self, *exc):
            return self.cm.__exit__(*exc)
    monkeypatch.setattr(led0, "_fence", lambda: _AdvAcq())
    lease0 = acquire(led0, "dp_" + "1" * 16)
    assert lease0["lease_expires_at"] == 115.0
    row0 = rows_of(cfg0)[0]
    assert row0["started_at"] == 105.0 and row0["heartbeat_at"] == 105.0

    # heartbeat sampled at 109 before waiting for the fence must not renew at 111.
    cfg1, led1 = new_ledger("lease-hb-fence")
    clock["t"] = 100.0
    lease1 = acquire(led1, "dp_" + "2" * 16)
    clock["t"] = 109.0
    monkeypatch.setattr(led1, "_fence", advancing(led1, 111.0))
    assert led1.heartbeat(lease1) is False
    row1 = rows_of(cfg1)[0]
    assert row1["status"] == "owner_lost"
    assert row1["reason"] in ("lease_expired_owner_live",
                              "lease_expired_owner_unknown")
    assert row1["lease_expires_at"] != 121.0

    # release sampled before fence cannot mark completed after expiry at 111.
    cfg2, led2 = new_ledger("lease-release-fence")
    clock["t"] = 100.0
    lease2 = acquire(led2, "dp_" + "3" * 16)
    clock["t"] = 109.0
    monkeypatch.setattr(led2, "_fence", advancing(led2, 111.0))
    led2.release(lease2, "completed")
    row2 = rows_of(cfg2)[0]
    assert row2["status"] == "owner_lost"
    assert row2["reason"] in ("lease_expired_owner_live",
                              "lease_expired_owner_unknown")
    assert row2["reason"] != "completed"

    # lease_owned also samples time inside the fence.
    cfg3, led3 = new_ledger("lease-owned-fence")
    clock["t"] = 100.0
    lease3 = acquire(led3, "dp_" + "4" * 16)
    clock["t"] = 109.0
    monkeypatch.setattr(led3, "_fence", advancing(led3, 111.0))
    assert led3.lease_owned(lease3) is False
    row3 = rows_of(cfg3)[0]
    assert row3["status"] == "owner_lost"

    # Bulk session release must never turn an expired active row into released.
    cfg4, led4 = new_ledger("lease-bulk-expired")
    clock["t"] = 100.0
    lease4 = acquire(led4, "dp_" + "5" * 16)
    clock["t"] = 120.0
    assert led4.release_session_slots(lease4["session_id"], "stop") == 0
    row4 = rows_of(cfg4)[0]
    assert row4["status"] == "owner_lost"
    assert row4["reason"] in ("lease_expired_owner_live",
                              "lease_expired_owner_unknown")


def test_observation_heartbeat_shutdown_time_advance_fails_success(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "hb-shutdown", {"label.txt": "hbs"})
    sid, _ = start_session(harness, repo)
    shots_before = len(evidence_shots(harness, sid))
    pid = read_state(harness, sid)["runtime"]["pid"]
    clock = {"t": time.time()}
    monkeypatch.setattr(slots_mod.time, "time", lambda: clock["t"])
    orig_stop = sess.HeartbeatThread.stop
    def stop_then_advance(self):
        orig_stop(self)
        clock["t"] += float(cfg.lease_sec) + 100.0
    monkeypatch.setattr(sess.HeartbeatThread, "stop", stop_then_advance)
    ctx = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    assert ei.value.code == "slot_lost"
    assert ei.value.blocked_by == "preview_render_slot"
    assert len(evidence_shots(harness, sid)) == shots_before
    rows = read_slots(harness)
    assert rows and all(r["status"] != "active" for r in rows)
    assert any(r["status"] == "owner_lost" for r in rows)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows)
    assert pid_alive(pid)


def test_queued_cancel_during_fence_and_make_request_pre_publish(harness, monkeypatch,
                                                                tmp_path):
    import threading
    from dataclasses import replace
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.runtime import RequestCancelled
    from aitelier.dev_preview.slots import SlotLedger

    base = _inproc_cfg(monkeypatch, harness)
    cfg = replace(base, state_root=harness["root"] / "queue-cancel-fence",
                  lease_sec=60.0, heartbeat_sec=2.0, slots=1,
                  queue_wait_sec=5.0, queue_max=4, slot_poll_sec=0.02)
    led = SlotLedger(cfg)
    holder = led.acquire(session_id="dp_" + "1" * 16, generation=1,
                         action="look", timeout=5,
                         cancel_check=lambda: False,
                         formal_check=lambda: {"formal_demand": False})
    waiter = SlotLedger(cfg)
    orig_fence = waiter._fence
    entered = threading.Event()
    proceed = threading.Event()
    count = {"n": 0}
    def fence_factory():
        count["n"] += 1
        if count["n"] == 1:
            return orig_fence()
        class _Block:
            def __enter__(self):
                entered.set()
                assert proceed.wait(5.0)
                self.cm = orig_fence()
                return self.cm.__enter__()
            def __exit__(self, *exc):
                return self.cm.__exit__(*exc)
        return _Block()
    monkeypatch.setattr(waiter, "_fence", fence_factory)
    cancel = threading.Event()
    result = {}
    def run_waiter():
        try:
            result["lease"] = waiter.acquire(
                session_id="dp_" + "2" * 16, generation=1, action="look",
                timeout=5, cancel_check=cancel.is_set,
                formal_check=lambda: {"formal_demand": False})
        except BaseException as exc:
            result["exc"] = exc
    thread = threading.Thread(target=run_waiter, daemon=True)
    thread.start()
    assert entered.wait(5.0)
    conn = sqlite3.connect(cfg.ledger_path)
    conn.row_factory = sqlite3.Row
    queued = [dict(r) for r in conn.execute("SELECT * FROM queue")]
    conn.close()
    assert len(queued) == 1, "waiter must be queued before the blocked fence"
    led.release(holder, "released")
    cancel.set()
    proceed.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert isinstance(result.get("exc"), PreviewError)
    assert result["exc"].code == "cancelled"
    assert "lease" not in result
    conn = sqlite3.connect(cfg.ledger_path)
    conn.row_factory = sqlite3.Row
    slots_now = [dict(r) for r in conn.execute("SELECT * FROM slots")]
    queue_now = [dict(r) for r in conn.execute("SELECT * FROM queue")]
    conn.close()
    assert not [r for r in slots_now if r["status"] == "active"]
    assert not any(r.get("session_id") == "dp_" + "2" * 16 for r in slots_now)
    assert queue_now == []
    assert any(r["slot_id"] == 1 and r["status"] == "released" and
               r["reason"] == "released" for r in slots_now)

    # Immediate-admission path also checks cancellation after fence acquisition.
    cfg2 = replace(cfg, state_root=harness["root"] / "queue-cancel-immediate")
    led2 = SlotLedger(cfg2)
    orig2 = led2._fence
    entered2, proceed2 = threading.Event(), threading.Event()
    class _Block2:
        def __enter__(self):
            entered2.set()
            assert proceed2.wait(5.0)
            self.cm = orig2()
            return self.cm.__enter__()
        def __exit__(self, *exc):
            return self.cm.__exit__(*exc)
    monkeypatch.setattr(led2, "_fence", lambda: _Block2())
    cancel2 = threading.Event()
    result2 = {}
    def run_immediate():
        try:
            result2["lease"] = led2.acquire(
                session_id="dp_" + "3" * 16, generation=1, action="look",
                timeout=5, cancel_check=cancel2.is_set,
                formal_check=lambda: {"formal_demand": False})
        except BaseException as exc:
            result2["exc"] = exc
    t2 = threading.Thread(target=run_immediate, daemon=True)
    t2.start()
    assert entered2.wait(5.0)
    cancel2.set()
    proceed2.set()
    t2.join(timeout=5.0)
    assert not t2.is_alive()
    assert isinstance(result2.get("exc"), PreviewError)
    assert result2["exc"].code == "cancelled" and "lease" not in result2
    conn = sqlite3.connect(cfg2.ledger_path)
    conn.row_factory = sqlite3.Row
    rows2 = [dict(r) for r in conn.execute("SELECT * FROM slots")]
    conn.close()
    assert not rows2

    # make_request never publishes a request file after cancellation.
    class _Flag:
        def __init__(self):
            self.v = False
        def is_set(self):
            return self.v
    req_sdir = tmp_path / "req-session"
    req_sdir.mkdir()
    runtime = {"pid": 123, "processes": []}
    flag = _Flag(); flag.v = True
    with pytest.raises(RequestCancelled):
        rt.make_request(base, req_sdir, "dp_" + "4" * 16, runtime, 1,
                        [{"type": "look"}], flag,
                        lambda: {"formal_demand": False})
    control = req_sdir / "tmp" / "control"
    assert not control.exists()

    flag2 = _Flag()
    real_wpd = rt.write_private_dir
    def wpd_then_cancel(path):
        out = real_wpd(path)
        if Path(path) == control:
            flag2.v = True
        return out
    monkeypatch.setattr(rt, "write_private_dir", wpd_then_cancel)
    with pytest.raises(RequestCancelled):
        rt.make_request(base, req_sdir, "dp_" + "4" * 16, runtime, 1,
                        [{"type": "look"}], flag2,
                        lambda: {"formal_demand": False})
    assert control.is_dir()
    assert not list(control.glob("*.request.json"))
    assert not list(control.glob("*.reply.json"))


def test_final_observation_log_collection_death_and_cancel(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.__main__ import _error_envelope

    cfg = _inproc_cfg(monkeypatch, harness)
    real_logs = sess._log_entries

    # 1) Runtime dies during log collection (after capture).
    repo = make_repo(harness["authorized"], "log-dead", {"label.txt": "ld"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    shots_before = len(evidence_shots(harness, sid))
    st0 = read_state(harness, sid)
    godot = next(p for p in st0["runtime"]["processes"] if p["role"] == "godot")
    def logs_then_die(sdir_, cfg_, *a, **kw):
        try:
            os.kill(godot["pid"], signal.SIGKILL)
        except OSError:
            pass
        deadline = time.monotonic() + 2.0
        while pid_alive(godot["pid"]) and time.monotonic() < deadline:
            time.sleep(0.01)
        return real_logs(sdir_, cfg_, *a, **kw)
    monkeypatch.setattr(sess, "_log_entries", logs_then_die)
    ctx = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    monkeypatch.setattr(sess, "_log_entries", real_logs)
    assert ei.value.code == "runtime_absent"
    assert len(evidence_shots(harness, sid)) == shots_before
    st_after = read_state(harness, sid)
    assert st_after["runtime"]["state"] in ("stopped", "failed")
    assert not pid_alive(godot["pid"])
    env = _error_envelope(cfg, "look", ctx.operation_id, ei.value,
                          session=st_after)
    assert env["ok"] is False and env["runtime"]["verified"] is False
    rows = read_slots(harness)
    assert all(r["status"] != "active" for r in rows)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows)
    assert any("not rendered" in (r.get("reason") or "") for r in rows)

    # 2) Cancellation arrives during log collection: stop own runtime, release
    # cancelled/not rendered, never completed, remove evidence.
    repo2 = make_repo(harness["authorized"], "log-cancel", {"label.txt": "lc"})
    sid2, _ = start_session(harness, repo2)
    shots2_before = len(evidence_shots(harness, sid2))
    st2_before = read_state(harness, sid2)
    pids2 = [p["pid"] for p in st2_before["runtime"]["processes"]]
    assert pids2 and all(pid_alive(p) for p in pids2)
    token = slots_mod.CancelToken()
    stop_calls = []
    real_stop = sess.stop_runtime
    def spy_stop(*a, **kw):
        stop_calls.append(a[0] if a else kw.get("runtime"))
        return real_stop(*a, **kw)
    def logs_then_cancel(sdir_, cfg_, *a, **kw):
        token._event.set()
        return real_logs(sdir_, cfg_, *a, **kw)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    monkeypatch.setattr(sess, "_log_entries", logs_then_cancel)
    ctx2 = sess.CommandContext(cfg, "look")
    ctx2.cancel = token
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_look(ctx2, SimpleNamespace(session_id=sid2, timeout=None))
    monkeypatch.setattr(sess, "stop_runtime", real_stop)
    monkeypatch.setattr(sess, "_log_entries", real_logs)
    assert ei2.value.code == "cancelled" and ei2.value.exit_code == 130
    assert stop_calls, "cancellation during logs must stop own runtime"
    assert len(evidence_shots(harness, sid2)) == shots2_before
    assert all(not pid_alive(p) for p in pids2)
    assert read_state(harness, sid2)["runtime"]["state"] == "stopped"
    rows2 = read_slots(harness)
    assert all(r["status"] != "active" for r in rows2)
    assert any(r["status"] == "released" and
               r["reason"] == "cancelled/not rendered" for r in rows2)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows2)


def test_second_capture_failure_removes_first_evidence_file(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "two-captures", {"label.txt": "tc"})
    sid, _ = start_session(harness, repo)
    shots_before = len(evidence_shots(harness, sid))
    pid = read_state(harness, sid)["runtime"]["pid"]
    real_parse = sess.parse_png_size_bytes
    calls = {"n": 0}
    def fail_second(data):
        calls["n"] += 1
        if calls["n"] == 2:
            return None
        return real_parse(data)
    monkeypatch.setattr(sess, "parse_png_size_bytes", fail_second)
    ctx = sess.CommandContext(cfg, "play")
    args = SimpleNamespace(
        session_id=sid,
        actions=json.dumps([{"type": "look"}, {"type": "look"}]),
        timeout=None)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_play(ctx, args)
    assert ei.value.code == "capture_failed"
    assert calls["n"] == 2
    assert len(evidence_shots(harness, sid)) == shots_before
    assert pid_alive(pid)
    assert all(r["status"] != "active" for r in read_slots(harness))


def test_unreadable_process_group_scan_fails_closed_preserves_residuals(
        harness, monkeypatch, tmp_path):
    from aitelier.dev_preview import runtime as rt
    cfg = _inproc_cfg(monkeypatch, harness)
    sdir = tmp_path / "scan-session"
    sdir.mkdir()
    sid = "dp_" + "7" * 16
    pgid = 424242
    if pgid == os.getpgrp():
        pgid += 1
    rec = {"role": "process_group", "pid": pgid, "pgid": pgid,
           "boot_id": boot_id(), "process_start_ticks": None,
           "status": "unknown", "reason": "group descendants remain"}
    runtime = {
        "state": "failed", "mode": "windowed", "display": None,
        "processes": [dict(rec)],
        "residual_processes": [{"pid": pgid, "role": "process_group",
                                "status": "unknown"}],
        "residual_records": [dict(rec)],
        "residual_unconfirmed": True,
    }
    real_scandir = rt.os.scandir
    def deny_proc(path="."):
        if str(path) == "/proc":
            raise PermissionError("mocked unreadable /proc")
        return real_scandir(path)
    monkeypatch.setattr(rt.os, "scandir", deny_proc)
    res = rt.stop_runtime(cfg, runtime, "formal_demand_parked",
                          session_dir=sdir, session_id=sid, display=None)
    assert res["stopped"] is False
    assert res["residual_processes"] and res["residual_records"]
    assert any(g.get("unreadable") is True and g.get("members") is None
               for g in res["residual_groups"])
    assert any(r.get("reason") == "process group scan unreadable"
               for r in res["residual_records"])
    assert any(r.get("reason") == "process group scan unreadable"
               for r in res["residual_processes"])
    # Residual-records fallback (no live process record) also fails closed.
    runtime2 = {
        "state": "failed", "processes": [],
        "residual_processes": [{"pid": pgid, "role": "process_group",
                                "status": "unknown"}],
        "residual_records": [dict(rec)],
        "residual_unconfirmed": True,
    }
    res2 = rt.stop_runtime(cfg, runtime2, "stop",
                           session_dir=sdir, session_id=sid)
    assert res2["stopped"] is False
    assert res2["residual_processes"] and res2["residual_records"]
    assert any(r.get("reason") == "process group scan unreadable"
               for r in res2["residual_processes"])


def test_missing_or_corrupt_manifest_refused_and_deleted_assets_removed(harness):
    from aitelier.dev_preview.envelope import write_private_file
    repo = make_repo(harness["authorized"], "manifest-corrupt",
                     {"label.txt": "m1", "drop.txt": "stale"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    manifest_orig = (sd / "manifest.json").read_bytes()
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    assert pid_alive(old_pid)
    assert (sd / "source" / "drop.txt").read_text() == "stale"
    (repo / "drop.txt").unlink()
    (repo / "label.txt").write_text("m2")
    for corrupt in (b"{bad", b"[]", b"{}", None):
        if corrupt is None:
            os.unlink(sd / "manifest.json")
        else:
            write_private_file(sd / "manifest.json", corrupt)
        cp = cli(harness, "reload", sid)
        env = parse_single(cp)
        assert cp.returncode != 0 and env["ok"] is False
        assert env["refusal"]["code"] == "manifest_invalid"
        assert env["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
        assert env["refusal"]["needs_reconciliation"] is True
        assert read_state(harness, sid)["generation"] == 1
        assert pid_alive(old_pid)
        assert (sd / "source" / "drop.txt").read_text() == "stale"
        assert (sd / "source" / "label.txt").read_text() == "m1"
        if corrupt is None:
            assert not (sd / "manifest.json").exists()
        else:
            assert (sd / "manifest.json").read_bytes() == corrupt
    # With the committed manifest restored, the deleted asset must be gone from
    # the new generation's session source.
    write_private_file(sd / "manifest.json", manifest_orig)
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    assert env["source"]["generation"] == 2
    assert "drop.txt" in env["result"]["deleted"]
    assert not (sd / "source" / "drop.txt").exists()
    assert (sd / "source" / "label.txt").read_text() == "m2"


def test_observation_stop_during_heartbeat_shutdown_is_not_overwritten(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "hb-stop-race",
                     {"label.txt": "race"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    shots_before = len(evidence_shots(harness, sid))
    st0 = read_state(harness, sid)
    old_pid = st0["runtime"]["pid"]
    rev_before = int(st0["lifecycle_revision"])
    assert pid_alive(old_pid)
    stop_ctx = sess.CommandContext(cfg, "stop")
    real_stop = sess.HeartbeatThread.stop
    fired = {"n": 0}

    def stop_then_cmd_stop(self):
        real_stop(self)
        if fired["n"] == 0:
            fired["n"] += 1
            sess.cmd_stop(stop_ctx, SimpleNamespace(session_id=sid))

    monkeypatch.setattr(sess.HeartbeatThread, "stop", stop_then_cmd_stop)
    ctx = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    monkeypatch.setattr(sess.HeartbeatThread, "stop", real_stop)
    assert fired["n"] == 1
    assert ei.value.code == "slot_lost"
    # Concurrent stop's fresh state must survive: never overwritten by stale
    # running/evidence_seq snapshot from observation rollback.
    st_after = read_state(harness, sid)
    assert st_after["runtime"]["state"] == "stopped"
    assert st_after["runtime"]["processes"] == []
    assert int(st_after["lifecycle_revision"]) > rev_before
    assert not pid_alive(old_pid)
    assert len(evidence_shots(harness, sid)) == shots_before
    rows = read_slots(harness)
    assert any(r["status"] == "released" and r["reason"] == "stopped"
               for r in rows)
    assert not any(r["status"] == "active" for r in rows)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows)


def test_observation_expiry_between_final_check_and_completion(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "expire-complete",
                     {"label.txt": "ec"})
    sid, _ = start_session(harness, repo)
    shots_before = len(evidence_shots(harness, sid))
    st0 = read_state(harness, sid)
    old_pid = st0["runtime"]["pid"]
    clock = {"t": time.time()}
    monkeypatch.setattr(slots_mod.time, "time", lambda: clock["t"])
    ctx = sess.CommandContext(cfg, "look")
    orig_release = ctx.ledger.release_checked

    def advance_then_release(lease, reason):
        clock["t"] += float(cfg.lease_sec) + 100.0
        return orig_release(lease, reason)

    monkeypatch.setattr(ctx.ledger, "release_checked", advance_then_release)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    assert ei.value.code == "slot_lost"
    assert len(evidence_shots(harness, sid)) == shots_before
    rows = read_slots(harness)
    assert rows
    assert any(r["status"] == "owner_lost" for r in rows)
    assert all(r["status"] != "active" for r in rows)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows)
    assert pid_alive(old_pid)


def test_web_expiry_between_final_check_and_completion(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "web-expire",
                     {"label.txt": "we"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    clock = {"t": time.time()}
    monkeypatch.setattr(slots_mod.time, "time", lambda: clock["t"])
    ctx = sess.CommandContext(cfg, "check")
    orig_release = ctx.ledger.release_checked

    def advance_on_complete(lease, reason):
        if reason == "completed":
            clock["t"] += float(cfg.lease_sec) + 100.0
        return orig_release(lease, reason)

    monkeypatch.setattr(ctx.ledger, "release_checked", advance_on_complete)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_check(ctx, SimpleNamespace(session_id=sid, web=True,
                                            timeout=None))
    assert ei.value.code == "slot_lost"
    assert not (sd / "evidence" / "web" / "index.html").exists()
    assert not (sd / "evidence" / "web").exists()
    rows = read_slots(harness)
    assert any(r["status"] == "owner_lost" for r in rows)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows)


def test_observation_cancel_during_heartbeat_shutdown_stops_runtime(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "hb-cancel",
                     {"label.txt": "hc"})
    sid, _ = start_session(harness, repo)
    shots_before = len(evidence_shots(harness, sid))
    st0 = read_state(harness, sid)
    pids = [p["pid"] for p in st0["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    token = slots_mod.CancelToken()
    ctx = sess.CommandContext(cfg, "look")
    ctx.cancel = token
    stop_calls = []
    real_stop = sess.stop_runtime

    def spy_stop(*a, **kw):
        stop_calls.append(a[0] if a else kw.get("runtime"))
        return real_stop(*a, **kw)

    real_hb_stop = sess.HeartbeatThread.stop
    fired = {"n": 0}

    def hb_stop_then_cancel(self):
        real_hb_stop(self)
        if fired["n"] == 0:
            fired["n"] += 1
            token._event.set()

    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    monkeypatch.setattr(sess.HeartbeatThread, "stop", hb_stop_then_cancel)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    assert ei.value.code == "cancelled" and ei.value.exit_code == 130
    assert fired["n"] == 1
    assert stop_calls, "heartbeat-shutdown cancel must stop own runtime"
    assert len(evidence_shots(harness, sid)) == shots_before
    assert all(not pid_alive(p) for p in pids)
    assert read_state(harness, sid)["runtime"]["state"] == "stopped"
    rows = read_slots(harness)
    assert all(r["status"] != "active" for r in rows)
    assert any(r["status"] == "released" and
               r["reason"] == "cancelled/not rendered" for r in rows)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows)


def test_manifest_digest_and_rollback_material_tampering_fail_closed(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import source as src
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.envelope import json_bytes, sha256_bytes, write_private_file

    cfg = _inproc_cfg(monkeypatch, harness)
    # 1) Structurally valid manifest with drop.txt entry removed while keeping
    # project.godot: digest mismatch must refuse before apply_sync (no deletes).
    repo = make_repo(harness["authorized"], "manifest-digest",
                     {"label.txt": "m1", "drop.txt": "stale"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    manifest0 = (sd / "manifest.json").read_bytes()
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    entries = json.loads(manifest0.decode())
    tampered = [e for e in entries if e["path"] != "drop.txt"]
    assert len(tampered) == len(entries) - 1
    write_private_file(sd / "manifest.json", json_bytes(tampered))
    (repo / "drop.txt").unlink()
    (repo / "label.txt").write_text("m2")
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    assert env["refusal"]["code"] == "manifest_invalid"
    assert read_state(harness, sid)["generation"] == 1
    assert pid_alive(old_pid)
    assert (sd / "source" / "drop.txt").read_text() == "stale"
    assert (sd / "source" / "label.txt").read_text() == "m1"
    write_private_file(sd / "manifest.json", manifest0)
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    assert env["source"]["generation"] == 2
    assert "drop.txt" in env["result"]["deleted"]
    assert not (sd / "source" / "drop.txt").exists()
    assert (sd / "source" / "label.txt").read_text() == "m2"

    # 2) Mixed-source rollback failure: changing a manifest hash to match the
    # mixed file must still fail closed (committed digest + previous material).
    repo2 = make_repo(harness["authorized"], "manifest-mixed",
                      {"a.txt": "old-a", "b.txt": "old-b"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    manifest2 = (sd2 / "manifest.json").read_bytes()
    state2 = (sd2 / "state.json").read_bytes()
    old_pid2 = read_state(harness, sid2)["runtime"]["pid"]
    (repo2 / "a.txt").write_text("new-a")
    (repo2 / "b.txt").write_text("new-b")
    real_write = src._apply_write

    def faulty_write(path, data, mode):
        if path.name == "b.txt" and data == b"new-b":
            raise OSError("injected B update failure")
        if path.name == "a.txt" and data == b"old-a":
            raise OSError("injected A restore failure")
        return real_write(path, data, mode)

    monkeypatch.setattr(src, "_apply_write", faulty_write)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid2,
                                             reuse_cache=False))
    monkeypatch.setattr(src, "_apply_write", real_write)
    assert ei.value.extra.get("rollback_material_preserved") is True
    assert (sd2 / "source" / "a.txt").read_text() == "new-a"
    assert (sd2 / "source" / "b.txt").read_text() == "old-b"
    entries2 = json.loads(manifest2.decode())
    new_a_sha = sha256_bytes(b"new-a")
    tampered2 = []
    for e in entries2:
        copy_e = dict(e)
        if copy_e["path"] == "a.txt":
            copy_e["sha256"] = new_a_sha
        tampered2.append(copy_e)
    tampered2_raw = json_bytes(tampered2)
    write_private_file(sd2 / "manifest.json", tampered2_raw)
    (repo2 / "a.txt").write_text("old-a")
    (repo2 / "b.txt").write_text("old-b")
    cp = cli(harness, "reload", sid2)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    assert read_state(harness, sid2)["generation"] == 1
    assert pid_alive(old_pid2)
    # Stop clears runtime residual while keeping the marker; then even if the
    # mutable session digest records match the tampered manifest, persisted
    # previous material must still reject it.
    cp = cli(harness, "stop", sid2)
    stop_env = parse_single(cp)
    assert cp.returncode == 0 and stop_env["ok"] is True
    st_stopped2 = read_state(harness, sid2)
    assert st_stopped2["runtime"]["state"] == "stopped"
    assert st_stopped2.get("rollback_reconciliation")
    state_after_fail = (sd2 / "state.json").read_bytes()
    st_tampered = json.loads(state_after_fail.decode())
    digest2 = sha256_bytes(tampered2_raw)
    st_tampered["manifest_sha256"] = digest2
    st_tampered["source"]["sync_manifest_sha256"] = digest2
    st_tampered["rollback_reconciliation"]["manifest_sha256"] = digest2
    write_private_file(sd2 / "state.json", json_bytes(st_tampered))
    cp = cli(harness, "reload", sid2)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "manifest_invalid"
    assert "rollback material" in env["refusal"]["detail"]
    assert read_state(harness, sid2)["generation"] == 1
    # Restore state bytes for clean fixture cleanup.
    write_private_file(sd2 / "state.json", state_after_fail)
    assert manifest2 != tampered2_raw


def test_crlf_project_probe_injection_and_verification_preserve_bytes(
        harness, tmp_path):
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview import source as src
    from aitelier.dev_preview import PROBE_AUTOLOAD_LINE
    from aitelier.dev_preview.envelope import sha256_bytes

    raw_crlf = (b'config_version=5\r\n\r\n[application]\r\n'
                b'config/name="Crlf"\r\nrun/main_scene="res://main.tscn"\r\n')
    raw_lf = raw_crlf.replace(b"\r\n", b"\n")
    probe_line = PROBE_AUTOLOAD_LINE.encode()
    for tag, raw in (("lf", raw_lf), ("crlf", raw_crlf)):
        d = tmp_path / f"probe-{tag}"
        d.mkdir()
        (d / "project.godot").write_bytes(raw)
        rt.install_probe(d)
        injected = (d / "project.godot").read_bytes()
        assert injected.startswith(raw)
        if tag == "crlf":
            assert b"\r\n" in injected
        else:
            assert b"\r\n" not in injected
        assert probe_line in injected
        entries = [{"path": "project.godot", "kind": "file",
                    "sha256": sha256_bytes(raw), "mode": 0o644,
                    "size": len(raw)}]
        assert src.source_mismatches(d, entries) == []
        assert rt.strip_probe_text(injected.decode("utf-8")) == \
            raw.decode("utf-8")
    # No-trailing-newline LF/CRLF projects also pass byte-exact verification.
    for tag, raw in (("nonl-lf", raw_lf.rstrip(b"\n")),
                     ("nonl-crlf", raw_crlf.rstrip(b"\r\n"))):
        d = tmp_path / f"probe-{tag}"
        d.mkdir()
        (d / "project.godot").write_bytes(raw)
        rt.install_probe(d)
        injected = (d / "project.godot").read_bytes()
        assert injected.startswith(raw)
        entries = [{"path": "project.godot", "kind": "file",
                    "sha256": sha256_bytes(raw), "mode": 0o644,
                    "size": len(raw)}]
        assert src.source_mismatches(d, entries) == []
    # Existing [autoload] section keeps CRLF bytes untouched around insertion.
    raw2 = (b'[application]\r\nconfig/name="Crlf2"\r\n\r\n[autoload]\r\n'
            b'foo="*res://foo.gd"\r\n')
    d2 = tmp_path / "probe-existing-autoload"
    d2.mkdir()
    (d2 / "project.godot").write_bytes(raw2)
    rt.install_probe(d2)
    expected = raw2.replace(b"[autoload]\r\n",
                            b"[autoload]\r\n" + probe_line + b"\r\n", 1)
    assert (d2 / "project.godot").read_bytes() == expected
    entries2 = [{"path": "project.godot", "kind": "file",
                 "sha256": sha256_bytes(raw2), "mode": 0o644,
                 "size": len(raw2)}]
    assert src.source_mismatches(d2, entries2) == []
    # Full fake CLI lifecycle with an actual CRLF project.godot.
    repo = make_repo(harness["authorized"], "crlf-game", {"label.txt": "crlf1"})
    (repo / "project.godot").write_bytes(raw_crlf)
    _git(repo, "add", "project.godot")
    _git(repo, "commit", "-q", "-m", "crlf project")
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    assert (sd / "source" / "project.godot").read_bytes().startswith(raw_crlf)
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True
    cp = cli(harness, "reload", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True
    (repo / "label.txt").write_text("crlf2")
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["source"]["generation"] == 2
    assert (sd / "source" / "project.godot").read_bytes().startswith(raw_crlf)
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True


def test_source_only_rollback_failure_on_stopped_session_can_stop_and_reload(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import source as src
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "stopped-rollback",
                     {"a.txt": "old-a", "b.txt": "old-b"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cp = cli(harness, "stop", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True
    st_stopped = read_state(harness, sid)
    assert st_stopped["runtime"]["state"] == "stopped"
    assert not st_stopped["runtime"].get("processes")
    (repo / "a.txt").write_text("new-a")
    (repo / "b.txt").write_text("new-b")
    real_write = src._apply_write

    def faulty_write(path, data, mode):
        if path.name == "b.txt" and data == b"new-b":
            raise OSError("injected B update failure")
        if path.name == "a.txt" and data == b"old-a":
            raise OSError("injected A restore failure")
        return real_write(path, data, mode)

    monkeypatch.setattr(src, "_apply_write", faulty_write)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                             reuse_cache=False))
    monkeypatch.setattr(src, "_apply_write", real_write)
    assert ei.value.extra.get("rollback_material_preserved") is True
    st_failed = read_state(harness, sid)
    assert st_failed["runtime"]["state"] == "failed"
    assert st_failed["runtime"].get("rollback_failed") is True
    assert not st_failed["runtime"].get("residual_unconfirmed")
    assert not st_failed["runtime"].get("residual_processes")
    assert not st_failed["runtime"].get("residual_records")
    marker = st_failed.get("rollback_reconciliation")
    assert marker and marker.get("rollback_material_preserved") is True
    mat = Path(marker["rollback_material"]) / "rollback_material"
    meta = json.loads((mat / "backups.json").read_text())
    for entry in meta["backups"]:
        if entry.get("had_prev") and entry.get("file"):
            Path(entry["dest"]).write_bytes((mat / entry["file"]).read_bytes())
    assert (sd / "source" / "a.txt").read_text() == "old-a"
    assert (sd / "source" / "b.txt").read_text() == "old-b"
    for _ in range(2):
        cp = cli(harness, "stop", sid)
        stop_env = parse_single(cp)
        assert cp.returncode == 0 and stop_env["ok"] is True
        assert stop_env["result"]["stopped"] is True
        assert stop_env["result"]["residual_processes"] == []
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    st_ok = read_state(harness, sid)
    assert "rollback_reconciliation" not in st_ok
    assert st_ok["runtime"]["state"] == "running"


def test_reload_snapshot_read_errors_abort_before_mutation(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "snapshot-err",
                     {"label.txt": "snap-old"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    manifest0 = (sd / "manifest.json").read_bytes()
    project0 = (sd / "source" / "project.godot").read_bytes()
    state0 = (sd / "state.json").read_bytes()
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    residents_before = len([r for r in record_lines(harness)
                            if r["kind"] == "resident"])
    (repo / "label.txt").write_text("snap-new")
    real_snap = sess._file_snapshot

    for target_name in ("manifest.json", "project.godot"):
        def flaky(path, target=target_name):
            if path.name == target:
                raise OSError("injected transient read error")
            return real_snap(path)
        monkeypatch.setattr(sess, "_file_snapshot", flaky)
        ctx = sess.CommandContext(cfg, "reload")
        with pytest.raises(PreviewError) as ei:
            sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                                 reuse_cache=False))
        assert ei.value.code == "snapshot_read_failed"
        assert "injected transient read error" in ei.value.detail
        assert (sd / "manifest.json").read_bytes() == manifest0
        assert (sd / "source" / "project.godot").read_bytes() == project0
        assert (sd / "source" / "label.txt").read_text() == "snap-old"
        assert (sd / "state.json").read_bytes() == state0
        assert read_state(harness, sid)["generation"] == 1
        assert pid_alive(old_pid)
        assert len([r for r in record_lines(harness)
                    if r["kind"] == "resident"]) == residents_before
        assert not list((sd / "tmp").glob("reload-*"))

    # Legacy None snapshot sentinel is rejected before mutation, never unlinks.
    def none_snap(path):
        return None if path.name == "manifest.json" else real_snap(path)
    monkeypatch.setattr(sess, "_file_snapshot", none_snap)
    ctx2 = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_reload(ctx2, SimpleNamespace(session_id=sid,
                                              reuse_cache=False))
    assert ei2.value.code == "snapshot_read_failed"
    assert (sd / "manifest.json").read_bytes() == manifest0
    assert (sd / "state.json").read_bytes() == state0
    assert pid_alive(old_pid)


def test_session_and_slot_lock_symlinks_refused_and_regular_open_no_follow(
        harness, monkeypatch, tmp_path):
    import fcntl
    from dataclasses import replace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.slots import SlotLedger

    def _try_exclusive(path: Path):
        fd = os.open(str(path), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # Symlinked session.lock is refused before flock/open; foreign lock stays free.
    sdir = tmp_path / "lock-session"
    sdir.mkdir()
    foreign = tmp_path / "foreign-session-lock"
    foreign.write_text("FOREIGN-SESSION-LOCK")
    os.symlink(str(foreign), str(sdir / "session.lock"))
    with pytest.raises((PreviewError, OSError)):
        with sess.session_lock(sdir):
            pass
    assert foreign.read_text() == "FOREIGN-SESSION-LOCK"
    _try_exclusive(foreign)

    # Symlinked preview-slots fence lock is refused; foreign lock stays free.
    cfg = _inproc_cfg(monkeypatch, harness)
    cfg2 = replace(cfg, state_root=harness["root"] / "slot-lock-symlink")
    cfg2.state_root.mkdir(parents=True)
    foreign2 = harness["root"] / "foreign-slot-lock"
    foreign2.write_text("FOREIGN-SLOT-LOCK")
    os.symlink(str(foreign2), str(cfg2.fence_path))
    with pytest.raises(OSError):
        with SlotLedger(cfg2)._fence():
            pass
    assert foreign2.read_text() == "FOREIGN-SLOT-LOCK"
    _try_exclusive(foreign2)

    # Normal lock opens use O_NOFOLLOW on regular private lock files.
    records = []
    real_open = os.open

    def record_open(path, flags, *a, **kw):
        name = str(path)
        if name.endswith("session.lock") or name.endswith("preview-slots.lock"):
            records.append((name, flags))
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", record_open)
    normal_sdir = tmp_path / "lock-session-normal"
    normal_sdir.mkdir()
    with sess.session_lock(normal_sdir):
        pass
    cfg3 = replace(cfg, state_root=harness["root"] / "slot-lock-normal")
    with SlotLedger(cfg3)._fence():
        pass
    assert any(n.endswith("session.lock") and
               (flags & os.O_NOFOLLOW) for n, flags in records)
    assert any(n.endswith("preview-slots.lock") and
               (flags & os.O_NOFOLLOW) for n, flags in records)
    monkeypatch.setattr(os, "open", real_open)


def test_parked_restore_resolves_symlink_godot_and_disk_identity_conflict(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "parked-cache",
                     {"label.txt": "pc"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    formal = {"formal_demand": True, "blocked_by": "formal_render_owner",
              "owner_kind": "active", "owner_id": "formal-park",
              "detail": "park for test"}
    sess.park_session(cfg, sess.SlotLedger(cfg), read_state(harness, sid),
                      sd, formal)
    stp = read_state(harness, sid)
    assert stp["runtime"]["state"] == "parked"
    assert not pid_alive(old_pid)
    recorded_key = (stp.get("cache") or {}).get("cache_key")
    assert recorded_key
    # Replace real .godot with a symlink to a foreign tree and make on-disk
    # cache identity conflict while the recorded key still looks valid.
    foreign = harness["root"] / "foreign-godot-tree"
    foreign.mkdir()
    (foreign / "marker.txt").write_text("FOREIGN-GODOT-MARKER")
    godot = sd / "source" / ".godot"
    if os.path.lexists(godot):
        if godot.is_dir() and not godot.is_symlink():
            shutil.rmtree(godot)
        else:
            godot.unlink()
    os.symlink(str(foreign), str(godot))
    ident_path = sd / "cache" / "identity.json"
    ident = json.loads(ident_path.read_text())
    ident["cache_key"] = "conflicting-disk-key"
    ident_path.write_text(json.dumps(ident))
    events = []
    real_resolve = sess.resolve_session_cache
    real_launch = sess._launch_runtime

    def spy_resolve(*a, **kw):
        events.append("resolve")
        return real_resolve(*a, **kw)

    def spy_launch(*a, **kw):
        events.append("launch")
        return real_launch(*a, **kw)

    monkeypatch.setattr(sess, "resolve_session_cache", spy_resolve)
    monkeypatch.setattr(sess, "_launch_runtime", spy_launch)
    ctx = sess.CommandContext(cfg, "look")
    env = sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    assert env["ok"] is True
    assert events[:2] == ["resolve", "launch"], events
    assert not os.path.islink(godot) and godot.is_dir()
    assert (foreign / "marker.txt").read_text() == "FOREIGN-GODOT-MARKER"
    assert json.loads(ident_path.read_text())["cache_key"] != \
        "conflicting-disk-key"
    assert read_state(harness, sid)["runtime"]["state"] == "running"


def test_rollback_material_preserved_false_when_backup_write_fails(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import source as src
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "material-fail",
                     {"a.txt": "old-a", "b.txt": "old-b"})
    sid, _ = start_session(harness, repo)
    (repo / "a.txt").write_text("new-a")
    (repo / "b.txt").write_text("new-b")
    real_write = src._apply_write

    def faulty_write(path, data, mode):
        if path.name == "b.txt" and data == b"new-b":
            raise OSError("injected B update failure")
        if path.name == "a.txt" and data == b"old-a":
            raise OSError("injected A restore failure")
        return real_write(path, data, mode)

    real_wpf = sess.write_private_file

    def fail_material_write(path, data, *a, **kw):
        if "/rollback_material/" in str(path):
            raise OSError("injected disk exhaustion")
        return real_wpf(path, data, *a, **kw)

    monkeypatch.setattr(src, "_apply_write", faulty_write)
    monkeypatch.setattr(sess, "write_private_file", fail_material_write)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                             reuse_cache=False))
    assert ei.value.extra.get("rollback_material_preserved") is False
    st = read_state(harness, sid)
    marker = st.get("rollback_reconciliation")
    assert marker and marker.get("rollback_material_preserved") is False
    assert any("rollback material persistence failed" in msg
               for msg in marker.get("rollback_errors", []))


def test_evidence_write_failure_removes_partial_file(tmp_path, monkeypatch):
    from aitelier.dev_preview import envelope as envmod

    path = tmp_path / "partial-evidence.png"
    monkeypatch.setattr(envmod.os, "fchmod",
                        lambda fd, mode: (_ for _ in ()).throw(
                            OSError("injected chmod failure")))
    with pytest.raises(OSError):
        envmod.write_exclusive_file(path, b"partial", 0o600)
    assert not path.exists()
    monkeypatch.setattr(envmod.os, "fchmod", os.fchmod)

    class _BadFile:
        def __init__(self, fd):
            self.fd = fd
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            os.close(self.fd)
            return False
        def write(self, data):
            raise OSError("injected full-disk write failure")

    real_fdopen = envmod.os.fdopen
    monkeypatch.setattr(envmod.os, "fdopen",
                        lambda fd, mode: _BadFile(fd))
    with pytest.raises(OSError):
        envmod.write_exclusive_file(path, b"partial", 0o600)
    assert not path.exists()
    monkeypatch.setattr(envmod.os, "fdopen", real_fdopen)


def test_process_group_scan_unicode_decode_error_fails_closed(monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import runtime as rt

    real_scandir = rt.os.scandir
    def fake_scandir(path="."):
        if str(path) == "/proc":
            return [SimpleNamespace(name="12345")]
        return real_scandir(path)
    monkeypatch.setattr(rt.os, "scandir", fake_scandir)
    real_read_text = rt.Path.read_text

    def bad_read_text(self, *a, **kw):
        if str(self).startswith("/proc/12345/"):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1,
                                     "mocked invalid proc name")
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(rt.Path, "read_text", bad_read_text)
    assert rt._proc_group_members(424242) is None
    rec = {"role": "process_group", "pid": 424242, "pgid": 424242,
           "boot_id": boot_id(), "process_start_ticks": None}
    verdict = rt.verify_process_record(rec, None, None, None)
    assert verdict["status"] == "unknown"
    assert "unreadable" in verdict["reason"]


def test_rollback_running_stopped_confirmed_source_failure_has_no_process_residual(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "running-rollback",
                     {"label.txt": "old"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    assert pid_alive(old_pid)
    (repo / "label.txt").write_text("new")
    real_restore = sess.restore_snapshot
    real_launch = sess._launch_runtime

    def fail_restore(backups):
        return ["injected restore failure"]

    def fail_launch(*a, **kw):
        raise PreviewError("runtime_start_failed", "injected launch failure",
                           status="failed", blocked_by="runtime_absent")

    monkeypatch.setattr(sess, "restore_snapshot", fail_restore)
    monkeypatch.setattr(sess, "_launch_runtime", fail_launch)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                             reuse_cache=False))
    monkeypatch.setattr(sess, "restore_snapshot", real_restore)
    monkeypatch.setattr(sess, "_launch_runtime", real_launch)
    assert ei.value.extra.get("rollback_material_preserved") is True
    assert not pid_alive(old_pid)
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("rollback_failed") is True
    assert not st["runtime"].get("residual_unconfirmed")
    assert not st["runtime"].get("residual_processes")
    assert not st["runtime"].get("residual_records")
    marker = st.get("rollback_reconciliation")
    assert marker and marker.get("rollback_material_preserved") is True
    assert (sd / "source" / "label.txt").read_text() == "new"
    # Repeated stops succeed (no empty unresolvable process residual).
    for _ in range(2):
        cp = cli(harness, "stop", sid)
        stop_env = parse_single(cp)
        assert cp.returncode == 0 and stop_env["ok"] is True
        assert stop_env["result"]["stopped"] is True
        assert stop_env["result"]["residual_processes"] == []
    cp = cli(harness, "reload", sid)
    blocked = parse_single(cp)
    assert cp.returncode != 0 and blocked["ok"] is False
    assert blocked["refusal"]["code"] == "source_reconciliation_required"
    assert blocked["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    assert "residual" not in blocked["refusal"]["detail"]
    assert read_state(harness, sid)["generation"] == 1
    mat = Path(marker["rollback_material"]) / "rollback_material"
    meta = json.loads((mat / "backups.json").read_text())
    for entry in meta["backups"]:
        if entry.get("had_prev") and entry.get("file"):
            Path(entry["dest"]).write_bytes((mat / entry["file"]).read_bytes())
    assert (sd / "source" / "label.txt").read_text() == "old"
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    assert env["source"]["generation"] == 2
    assert "rollback_reconciliation" not in read_state(harness, sid)
    assert read_state(harness, sid)["runtime"]["state"] == "running"


def test_cancel_during_final_settlement_fence_observation_and_web(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    # 1) Observation: cancel is set while acquiring the final release fence.
    repo = make_repo(harness["authorized"], "final-cancel-look",
                     {"label.txt": "fcl"})
    sid, _ = start_session(harness, repo)
    shots_before = len(evidence_shots(harness, sid))
    st0 = read_state(harness, sid)
    pids = [p["pid"] for p in st0["runtime"]["processes"]]
    token = slots_mod.CancelToken()
    ctx = sess.CommandContext(cfg, "look")
    ctx.cancel = token
    stop_calls = []
    real_stop = sess.stop_runtime

    def spy_stop(*a, **kw):
        stop_calls.append(a[0] if a else kw.get("runtime"))
        return real_stop(*a, **kw)

    armed = {"hb": False, "fired": False}
    real_hb_stop = sess.HeartbeatThread.stop

    def hb_stop_then_arm(self):
        real_hb_stop(self)
        armed["hb"] = True

    orig_fence = ctx.ledger._fence

    def fence_factory():
        cm = orig_fence()
        class _F:
            def __enter__(self):
                if armed["hb"] and not armed["fired"]:
                    armed["fired"] = True
                    token._event.set()
                return cm.__enter__()
            def __exit__(self, *exc):
                return cm.__exit__(*exc)
        return _F()

    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    monkeypatch.setattr(sess.HeartbeatThread, "stop", hb_stop_then_arm)
    monkeypatch.setattr(ctx.ledger, "_fence", fence_factory)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    assert ei.value.code == "cancelled" and ei.value.exit_code == 130
    assert armed["fired"] is True
    assert stop_calls, "final-settlement cancellation must stop own runtime"
    assert len(evidence_shots(harness, sid)) == shots_before
    assert all(not pid_alive(p) for p in pids)
    assert read_state(harness, sid)["runtime"]["state"] == "stopped"
    rows = read_slots(harness)
    assert all(r["status"] != "active" for r in rows)
    assert any(r["status"] == "released" and
               r["reason"] == "cancelled/not rendered" for r in rows)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows)

    # 2) Web check: cancel during final release fence -> cancelled, no success.
    repo2 = make_repo(harness["authorized"], "final-cancel-web",
                      {"label.txt": "fcw"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    token2 = slots_mod.CancelToken()
    ctx2 = sess.CommandContext(cfg, "check")
    ctx2.cancel = token2
    armed2 = {"hb": False, "fired": False}

    def hb_stop_then_arm2(self):
        real_hb_stop(self)
        armed2["hb"] = True

    orig_fence2 = ctx2.ledger._fence

    def fence_factory2():
        cm = orig_fence2()
        class _F:
            def __enter__(self):
                if armed2["hb"] and not armed2["fired"]:
                    armed2["fired"] = True
                    token2._event.set()
                return cm.__enter__()
            def __exit__(self, *exc):
                return cm.__exit__(*exc)
        return _F()

    monkeypatch.setattr(sess.HeartbeatThread, "stop", hb_stop_then_arm2)
    monkeypatch.setattr(ctx2.ledger, "_fence", fence_factory2)
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_check(ctx2, SimpleNamespace(session_id=sid2, web=True,
                                             timeout=None))
    assert ei2.value.code == "cancelled" and ei2.value.exit_code == 130
    assert armed2["fired"] is True
    assert not (sd2 / "evidence" / "web" / "index.html").exists()
    rows2 = read_slots(harness)
    assert all(r["status"] != "active" for r in rows2)
    assert any(r["status"] == "released" and
               r["reason"] == "cancelled/not rendered" for r in rows2)
    assert not any(r["status"] == "released" and r["reason"] == "completed"
                   for r in rows2)


def test_web_admission_releases_lease_on_post_acquire_failure(harness, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "web-lease-leak",
                     {"label.txt": "wll"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    real_lock = sess.session_lock
    calls = {"n": 0}

    @contextmanager
    def flaky_lock(sdir):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PreviewError(
                "session_layout_invalid",
                "injected post-acquire session lock failure",
                status="failed", blocked_by="source_boundary")
        with real_lock(sdir):
            yield

    monkeypatch.setattr(sess, "session_lock", flaky_lock)
    ctx = sess.CommandContext(cfg, "check")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_check(ctx, SimpleNamespace(session_id=sid, web=True,
                                            timeout=None))
    assert ei.value.code == "session_layout_invalid"
    assert calls["n"] >= 2
    rows = read_slots(harness)
    assert rows and all(r["status"] != "active" for r in rows)
    assert any(r["status"] == "released" and
               r["reason"] == "failed/not rendered" for r in rows)
    assert not (sd / "evidence" / "web" / "index.html").exists()


def test_preview_ledger_isolation_rejects_alias_symlink_and_formal_schema(
        harness, monkeypatch, tmp_path):
    from dataclasses import replace
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.slots import SlotLedger

    def table_names(path_or_conn) -> set[str]:
        if isinstance(path_or_conn, Path):
            conn = sqlite3.connect(path_or_conn)
        else:
            conn = path_or_conn
        try:
            return {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            if isinstance(path_or_conn, Path):
                conn.close()

    # 1) Identical preview-ledger/formal-owners path is rejected by config
    # validation before any preview tables are created.
    alias_root = tmp_path / "ledger-alias-state"
    alias_root.mkdir()
    alias_db = alias_root / "preview-slots.sqlite3"
    create_formal_db(alias_db)
    assert table_names(alias_db) == {"render_owners"}
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(alias_root),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(alias_db)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "config_invalid"
    assert env["refusal"]["blocked_by"] == "not_authorized"
    assert table_names(alias_db) == {"render_owners"}

    # 2) Hardlink identity alias (same inode) is rejected by config validation.
    hard_root = tmp_path / "ledger-hard-state"
    hard_root.mkdir()
    os.link(harness["owners_db"], hard_root / "preview-slots.sqlite3")
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(hard_root)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert "slots" not in table_names(harness["owners_db"])

    # 3) Symlinked preview ledger is rejected before creating state/tables.
    sym_root = tmp_path / "ledger-sym-state"
    sym_root.mkdir()
    foreign = tmp_path / "foreign-preview-ledger.sqlite3"
    create_formal_db(foreign)
    os.symlink(str(foreign), str(sym_root / "preview-slots.sqlite3"))
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(sym_root)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert table_names(foreign) == {"render_owners"}
    cfg = _inproc_cfg(monkeypatch, harness)
    cfg_sym = replace(cfg, state_root=sym_root)
    with pytest.raises(PreviewError) as eis:
        SlotLedger(cfg_sym).acquire(
            session_id="dp_" + "1" * 16, generation=1, action="look",
            timeout=1, cancel_check=lambda: False,
            formal_check=lambda: {"formal_demand": False})
    assert eis.value.code == "config_invalid"
    assert table_names(foreign) == {"render_owners"}

    # 4) Existing preview ledger DB containing formal render_owners schema (copy)
    # refuses before adding slots/queue tables.
    copy_root = tmp_path / "ledger-copy-state"
    copy_root.mkdir()
    shutil.copy2(harness["owners_db"], copy_root / "preview-slots.sqlite3")
    cfg_copy = replace(cfg, state_root=copy_root)
    with pytest.raises(PreviewError) as eic:
        SlotLedger(cfg_copy).acquire(
            session_id="dp_" + "2" * 16, generation=1, action="look",
            timeout=1, cancel_check=lambda: False,
            formal_check=lambda: {"formal_demand": False})
    assert eic.value.code == "config_invalid"
    tabs = table_names(copy_root / "preview-slots.sqlite3")
    assert "render_owners" in tabs
    assert "slots" not in tabs and "queue" not in tabs

    # 5) In-memory substitute carrying render_owners: schema init must reject
    # before creating preview tables or inserting any preview owner.
    mem_uri = "file:preview_ledger_mem_probe?mode=memory&cache=shared"
    keeper = sqlite3.connect(mem_uri, uri=True)
    keeper.row_factory = sqlite3.Row
    keeper.executescript(FORMAL_SCHEMA)
    keeper.commit()
    real_connect = sqlite3.connect

    def fake_connect(*a, **kw):
        return real_connect(mem_uri, uri=True)

    cfg_mem = replace(cfg, state_root=tmp_path / "ledger-mem-state")
    monkeypatch.setattr(slots_mod.sqlite3, "connect", fake_connect)
    try:
        with pytest.raises(PreviewError) as eim:
            SlotLedger(cfg_mem).acquire(
                session_id="dp_" + "3" * 16, generation=1, action="look",
                timeout=1, cancel_check=lambda: False,
                formal_check=lambda: {"formal_demand": False})
    finally:
        monkeypatch.setattr(slots_mod.sqlite3, "connect", real_connect)
        mem_tables = table_names(keeper)
        mem_rows = keeper.execute(
            "SELECT COUNT(*) FROM render_owners").fetchone()[0]
        keeper.close()
    assert eim.value.code == "config_invalid"
    assert "render_owners" in mem_tables
    assert "slots" not in mem_tables and "queue" not in mem_tables
    assert mem_rows == 0


def test_manifest_digest_fields_must_both_exist_and_agree(harness):
    from aitelier.dev_preview.envelope import (json_bytes, sha256_bytes,
                                               write_private_file)
    repo = make_repo(harness["authorized"], "manifest-digest-fields",
                     {"label.txt": "m1", "drop.txt": "stale"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    manifest0 = (sd / "manifest.json").read_bytes()
    state0 = (sd / "state.json").read_bytes()
    old_pid = read_state(harness, sid)["runtime"]["pid"]
    entries = json.loads(manifest0.decode())
    tampered = [e for e in entries if e["path"] != "drop.txt"]
    assert len(tampered) == len(entries) - 1
    tampered_raw = json_bytes(tampered)
    tampered_digest = sha256_bytes(tampered_raw)
    write_private_file(sd / "manifest.json", tampered_raw)
    (repo / "drop.txt").unlink()
    # Change only the top-level manifest_sha256 field.
    st_top = json.loads(state0.decode())
    st_top["manifest_sha256"] = tampered_digest
    write_private_file(sd / "state.json", json_bytes(st_top))
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "manifest_invalid"
    assert env["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    assert "disagree" in env["refusal"]["detail"]
    assert read_state(harness, sid)["generation"] == 1
    assert pid_alive(old_pid)
    assert (sd / "source" / "drop.txt").read_text() == "stale"
    # Change only source.sync_manifest_sha256.
    st_src = json.loads(state0.decode())
    st_src["source"]["sync_manifest_sha256"] = tampered_digest
    write_private_file(sd / "state.json", json_bytes(st_src))
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "manifest_invalid"
    assert "disagree" in env["refusal"]["detail"]
    assert read_state(harness, sid)["generation"] == 1
    assert (sd / "source" / "drop.txt").read_text() == "stale"
    # Missing one field also fails closed even when the other is valid.
    st_missing = json.loads(state0.decode())
    st_missing.pop("manifest_sha256")
    write_private_file(sd / "state.json", json_bytes(st_missing))
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "manifest_invalid"
    # Restore committed manifest/state; valid reload still deletes stale asset.
    write_private_file(sd / "manifest.json", manifest0)
    write_private_file(sd / "state.json", state0)
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    assert env["source"]["generation"] == 2
    assert "drop.txt" in env["result"]["deleted"]
    assert not (sd / "source" / "drop.txt").exists()


def test_probe_injection_autoload_header_whitespace_and_inline_comments(
        harness, tmp_path):
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview import source as src
    from aitelier.dev_preview import PROBE_AUTOLOAD_LINE
    from aitelier.dev_preview.envelope import sha256_bytes

    probe_line = PROBE_AUTOLOAD_LINE.encode()
    cases = [
        ("lf-spaces",
         b'[application]\nconfig/name="X"\n\n[autoload]   \n'
         b'foo="*res://foo.gd"\n'),
        ("crlf-spaces",
         b'[application]\r\nconfig/name="X"\r\n\r\n[autoload]   \r\n'
         b'foo="*res://foo.gd"\r\n'),
        ("lf-comment",
         b'[application]\nconfig/name="X"\n[autoload]  # autoloads\n'
         b'foo="*res://foo.gd"\n'),
        ("crlf-comment",
         b'[application]\r\nconfig/name="X"\r\n[autoload]  # autoloads\r\n'
         b'foo="*res://foo.gd"\r\n'),
    ]
    for name, raw in cases:
        d = tmp_path / ("probe-" + name)
        d.mkdir()
        (d / "project.godot").write_bytes(raw)
        rt.install_probe(d)
        injected = (d / "project.godot").read_bytes()
        nl = b"\r\n" if b"\r\n" in raw else b"\n"
        lines = raw.splitlines(keepends=True)
        header_end = None
        for line in lines:
            if line.lstrip().startswith(b"[autoload]"):
                header_end = sum(len(x) for x in lines[:lines.index(line) + 1])
                break
        assert header_end is not None
        expected = raw[:header_end] + probe_line + nl + raw[header_end:]
        assert injected == expected, (name, injected, expected)
        # Header bytes (including trailing whitespace/comment/newline) are exact.
        assert injected.startswith(raw[:header_end])
        assert raw in src.probe_original_candidates(injected)
        entries = [{"path": "project.godot", "kind": "file",
                    "sha256": sha256_bytes(raw), "mode": 0o644,
                    "size": len(raw)}]
        assert src.source_mismatches(d, entries) == []
    # Header at EOF with trailing whitespace/comment and no trailing newline.
    for name, raw, nl in (
            ("eof-spaces-lf", b'[application]\nconfig/name="X"\n[autoload]   ', b"\n"),
            ("eof-comment-crlf", b'[application]\r\nconfig/name="X"\r\n[autoload] # c', b"\r\n")):
        d = tmp_path / ("probe-" + name)
        d.mkdir()
        (d / "project.godot").write_bytes(raw)
        rt.install_probe(d)
        injected = (d / "project.godot").read_bytes()
        assert injected == raw + nl + probe_line + nl
        assert raw in src.probe_original_candidates(injected)
        entries = [{"path": "project.godot", "kind": "file",
                    "sha256": sha256_bytes(raw), "mode": 0o644,
                    "size": len(raw)}]
        assert src.source_mismatches(d, entries) == []


def test_rollback_material_failure_message_says_not_preserved(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "material-message",
                     {"label.txt": "old"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    (repo / "label.txt").write_text("new")
    real_restore = sess.restore_snapshot
    real_probe = sess.install_probe
    real_wpf = sess.write_private_file

    def fail_restore(backups):
        return ["injected restore failure"]

    def fail_probe(dir_):
        real_probe(dir_)
        if Path(dir_).resolve() == (sd / "source").resolve():
            raise OSError("injected post-apply probe failure")

    def fail_material_write(path, data, *a, **kw):
        if "/rollback_material/" in str(path):
            raise OSError("injected disk exhaustion")
        return real_wpf(path, data, *a, **kw)

    monkeypatch.setattr(sess, "restore_snapshot", fail_restore)
    monkeypatch.setattr(sess, "install_probe", fail_probe)
    monkeypatch.setattr(sess, "write_private_file", fail_material_write)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                             reuse_cache=False))
    assert ei.value.code == "reload_rollback_failed"
    assert ei.value.extra.get("rollback_material_preserved") is False
    assert "rollback material not preserved" in ei.value.detail
    assert "preserved" not in ei.value.detail.replace(
        "not preserved", "")
    st = read_state(harness, sid)
    assert st["rollback_reconciliation"]["rollback_material_preserved"] is False
    monkeypatch.setattr(sess, "restore_snapshot", real_restore)
    monkeypatch.setattr(sess, "install_probe", real_probe)
    monkeypatch.setattr(sess, "write_private_file", real_wpf)

    # Formal-yield rollback message also reflects failed material persistence.
    repo2 = make_repo(harness["authorized"], "material-message-formal",
                      {"label.txt": "old"})
    sid2, _ = start_session(harness, repo2)
    (repo2 / "label.txt").write_text("new")
    real_formal = sess.check_formal_demand
    formal_after_apply = {"v": False}
    real_apply = sess.apply_sync

    def apply_then_arm(*a, **kw):
        out = real_apply(*a, **kw)
        formal_after_apply["v"] = True
        return out

    def formal_wrapper(cfg_):
        if formal_after_apply["v"]:
            return {"formal_demand": True,
                    "blocked_by": "formal_render_owner",
                    "owner_kind": "active", "owner_id": "formal-x",
                    "detail": "formal demand after apply"}
        return real_formal(cfg_)

    monkeypatch.setattr(sess, "apply_sync", apply_then_arm)
    monkeypatch.setattr(sess, "check_formal_demand", formal_wrapper)
    monkeypatch.setattr(sess, "restore_snapshot", fail_restore)
    monkeypatch.setattr(sess, "write_private_file", fail_material_write)
    ctx2 = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_reload(ctx2, SimpleNamespace(session_id=sid2,
                                              reuse_cache=False))
    assert ei2.value.code == "reload_rollback_failed"
    assert ei2.value.extra.get("rollback_material_preserved") is False
    assert "rollback material not preserved" in ei2.value.detail
    monkeypatch.setattr(sess, "apply_sync", real_apply)
    monkeypatch.setattr(sess, "check_formal_demand", real_formal)
    monkeypatch.setattr(sess, "restore_snapshot", real_restore)
    monkeypatch.setattr(sess, "install_probe", real_probe)
    monkeypatch.setattr(sess, "write_private_file", real_wpf)

    # PreviewError path also carries the aligned human-readable note.
    repo3 = make_repo(harness["authorized"], "material-message-previewerr",
                      {"label.txt": "old"})
    sid3, _ = start_session(harness, repo3)
    sd3 = session_dir(harness, sid3)
    (repo3 / "label.txt").write_text("new")
    real_formal3 = sess.check_formal_demand

    def fail_probe_preview_error(dir_):
        real_probe(dir_)
        if Path(dir_).resolve() == (sd3 / "source").resolve():
            raise PreviewError("probe_failed", "injected probe install failure",
                               status="failed", blocked_by="source_boundary")

    monkeypatch.setattr(sess, "install_probe", fail_probe_preview_error)
    monkeypatch.setattr(sess, "restore_snapshot", fail_restore)
    monkeypatch.setattr(sess, "write_private_file", fail_material_write)
    monkeypatch.setattr(sess, "check_formal_demand", real_formal3)
    ctx3 = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei3:
        sess.cmd_reload(ctx3, SimpleNamespace(session_id=sid3,
                                              reuse_cache=False))
    assert ei3.value.code == "probe_failed"
    assert ei3.value.extra.get("rollback_material_preserved") is False
    assert "rollback material not preserved" in ei3.value.detail
    assert "rollback material not preserved" in str(ei3.value)


def test_formal_yield_rollback_running_source_failure_has_no_process_residual(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "formal-yield-rollback",
                     {"label.txt": "old"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    st0 = read_state(harness, sid)
    old_pids = [p["pid"] for p in st0["runtime"]["processes"]]
    assert old_pids and all(pid_alive(p) for p in old_pids)
    (repo / "label.txt").write_text("new")
    real_apply = sess.apply_sync
    real_formal = sess.check_formal_demand
    real_restore = sess.restore_snapshot
    armed = {"formal": False}

    def apply_then_arm_formal(*a, **kw):
        out = real_apply(*a, **kw)
        armed["formal"] = True
        return out

    def formal_after_apply(cfg_):
        if armed["formal"]:
            return {"formal_demand": True,
                    "blocked_by": "formal_render_owner",
                    "owner_kind": "active", "owner_id": "formal-yield",
                    "detail": "formal demand immediately after source apply"}
        return real_formal(cfg_)

    def fail_restore(backups):
        return ["injected source restore failure"]

    monkeypatch.setattr(sess, "apply_sync", apply_then_arm_formal)
    monkeypatch.setattr(sess, "check_formal_demand", formal_after_apply)
    monkeypatch.setattr(sess, "restore_snapshot", fail_restore)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                             reuse_cache=False))
    monkeypatch.setattr(sess, "apply_sync", real_apply)
    monkeypatch.setattr(sess, "check_formal_demand", real_formal)
    monkeypatch.setattr(sess, "restore_snapshot", real_restore)
    assert ei.value.code == "reload_rollback_failed"
    assert ei.value.extra.get("rollback_material_preserved") is True
    assert ei.value.needs_reconciliation is True
    assert all(not pid_alive(p) for p in old_pids)
    st = read_state(harness, sid)
    assert st["generation"] == 1
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("rollback_failed") is True
    assert st["runtime"].get("last_stop_ok") is True
    assert not st["runtime"].get("residual_unconfirmed")
    assert not st["runtime"].get("residual_processes")
    assert not st["runtime"].get("residual_records")
    marker = st.get("rollback_reconciliation")
    assert marker and marker.get("rollback_material_preserved") is True
    assert (sd / "source" / "label.txt").read_text() == "new"
    for _ in range(2):
        cp = cli(harness, "stop", sid)
        stop_env = parse_single(cp)
        assert cp.returncode == 0 and stop_env["ok"] is True
        assert stop_env["result"]["stopped"] is True
        assert stop_env["result"]["residual_processes"] == []
    cp = cli(harness, "reload", sid)
    blocked = parse_single(cp)
    assert cp.returncode != 0 and blocked["ok"] is False
    assert blocked["refusal"]["code"] == "source_reconciliation_required"
    assert blocked["refusal"]["blocked_by"] == "owner_lost_requires_reconciliation"
    assert "residual" not in blocked["refusal"]["detail"]
    assert read_state(harness, sid)["generation"] == 1
    mat = Path(marker["rollback_material"]) / "rollback_material"
    meta = json.loads((mat / "backups.json").read_text())
    for entry in meta["backups"]:
        if entry.get("had_prev") and entry.get("file"):
            Path(entry["dest"]).write_bytes((mat / entry["file"]).read_bytes())
    assert (sd / "source" / "label.txt").read_text() == "old"
    cp = cli(harness, "reload", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    assert env["source"]["generation"] == 2
    assert "rollback_reconciliation" not in read_state(harness, sid)
    assert read_state(harness, sid)["runtime"]["state"] == "running"


def test_preview_paths_never_alias_formal_owners_or_deployment_lock(
        harness, monkeypatch, tmp_path):
    from dataclasses import replace
    from aitelier.dev_preview import config as cfgmod
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.slots import SlotLedger

    base = _inproc_cfg(monkeypatch, harness)

    def assert_unchanged(path: Path, data: bytes, mode: int) -> None:
        assert path.read_bytes() == data
        assert stat.S_IMODE(path.stat().st_mode) == mode

    def direct_fence_refuses(cfg_bad, targets):
        opened = []
        real_open = os.open

        def spy_open(path, flags, *a, **kw):
            if any(os.path.abspath(str(path)) == os.path.abspath(str(t))
                   for t in targets):
                opened.append(str(path))
            return real_open(path, flags, *a, **kw)

        monkeypatch.setattr(os, "open", spy_open)
        try:
            with pytest.raises(PreviewError) as ei:
                with SlotLedger(cfg_bad)._fence():
                    pass
        finally:
            monkeypatch.setattr(os, "open", real_open)
        assert ei.value.code == "config_invalid"
        assert ei.value.blocked_by == "not_authorized"
        assert opened == []

    # 1) Explicit deployment lock used as preview fence path.
    fence_root = tmp_path / "dep-lock-as-fence"
    fence_root.mkdir()
    fence = fence_root / "preview-slots.lock"
    fence.write_bytes(b"FORMAL-DEPLOYMENT-LOCK\n")
    fence.chmod(0o644)
    fdata, fmode = fence.read_bytes(), stat.S_IMODE(fence.stat().st_mode)
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(fence_root))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK", str(fence))
    opened = []
    real_open = os.open

    def spy_load_open(path, flags, *a, **kw):
        if os.path.abspath(str(path)) in (os.path.abspath(str(fence)),
                                          os.path.abspath(str(fence))):
            opened.append(str(path))
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", spy_load_open)
    try:
        with pytest.raises(PreviewError) as eil:
            cfgmod.load_config()
    finally:
        monkeypatch.setattr(os, "open", real_open)
    assert eil.value.code == "config_invalid"
    assert opened == []
    assert_unchanged(fence, fdata, fmode)
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(fence_root),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(fence)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_unchanged(fence, fdata, fmode)
    direct_fence_refuses(
        replace(base, state_root=fence_root, deployment_lock=fence), [fence])
    assert_unchanged(fence, fdata, fmode)

    # 2) Explicit deployment lock used as preview ledger path.
    ledger_root = tmp_path / "dep-lock-as-ledger"
    ledger_root.mkdir()
    dep_ledger = ledger_root / "preview-slots.sqlite3"
    dep_ledger.write_bytes(b"FORMAL-DEPLOYMENT-LOCK-LEDGER\n")
    dep_ledger.chmod(0o644)
    ldata, lmode = dep_ledger.read_bytes(), stat.S_IMODE(dep_ledger.stat().st_mode)
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(ledger_root),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(dep_ledger)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_unchanged(dep_ledger, ldata, lmode)
    assert not (ledger_root / "preview-slots.lock").exists()
    cfg_bad = replace(base, state_root=ledger_root, deployment_lock=dep_ledger)
    with pytest.raises(PreviewError) as eid:
        SlotLedger(cfg_bad).acquire(
            session_id="dp_" + "5" * 16, generation=1, action="look",
            timeout=1, cancel_check=lambda: False,
            formal_check=lambda: {"formal_demand": False})
    assert eid.value.code == "config_invalid"
    assert_unchanged(dep_ledger, ldata, lmode)
    assert not (ledger_root / "preview-slots.lock").exists()

    # 3) Formal owners database used as preview fence path.
    owners_root = tmp_path / "owners-as-fence"
    owners_root.mkdir()
    owners_lock = owners_root / "deployment-admission.lock"
    owners_lock.write_bytes(b"DERIVED-LOCK")
    owners_fence_db = owners_root / "preview-slots.lock"
    create_formal_db(owners_fence_db)
    owners_fence_db.chmod(0o644)
    odata, omode = (owners_fence_db.read_bytes(),
                    stat.S_IMODE(owners_fence_db.stat().st_mode))
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(owners_root),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(owners_fence_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(owners_lock)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_unchanged(owners_fence_db, odata, omode)
    assert "slots" not in {
        r[0] for r in sqlite3.connect(owners_fence_db).execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    direct_fence_refuses(
        replace(base, state_root=owners_root, formal_owners_db=owners_fence_db,
                deployment_lock=owners_lock), [owners_fence_db])
    assert_unchanged(owners_fence_db, odata, omode)

    # 4) Symlinked preview fence target is the formal deployment lock.
    sym_root = tmp_path / "sym-fence-formal-lock"
    sym_root.mkdir()
    sym_lock = sym_root / "deployment-admission.lock"
    sym_lock.write_bytes(b"SYMLINK-FORMAL-LOCK\n")
    sym_lock.chmod(0o644)
    sdata, smode = sym_lock.read_bytes(), stat.S_IMODE(sym_lock.stat().st_mode)
    os.symlink(str(sym_lock), str(sym_root / "preview-slots.lock"))
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(sym_root),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(sym_lock)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_unchanged(sym_lock, sdata, smode)
    direct_fence_refuses(
        replace(base, state_root=sym_root, deployment_lock=sym_lock), [sym_lock])
    assert_unchanged(sym_lock, sdata, smode)

    # 5) Hardlinked preview fence target is a formal owners database.
    hard_root = tmp_path / "hard-fence-formal-owners"
    hard_root.mkdir()
    hard_formal = tmp_path / "hard-formal"
    hard_formal.mkdir()
    hard_db = hard_formal / "owners.sqlite3"
    create_formal_db(hard_db)
    hard_lock = hard_formal / "deployment-admission.lock"
    hard_lock.write_bytes(b"HARD-FORMAL-LOCK")
    hdata, hmode = hard_db.read_bytes(), stat.S_IMODE(hard_db.stat().st_mode)
    os.link(str(hard_db), str(hard_root / "preview-slots.lock"))
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(hard_root),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(hard_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(hard_lock)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_unchanged(hard_db, hdata, hmode)
    direct_fence_refuses(
        replace(base, state_root=hard_root, formal_owners_db=hard_db,
                deployment_lock=hard_lock), [hard_db])
    assert_unchanged(hard_db, hdata, hmode)

    # 6) Derived default deployment lock path (no explicit override) alias.
    derived_root = tmp_path / "derived-lock-state"
    derived_root.mkdir()
    derived_formal = tmp_path / "derived-formal"
    derived_formal.mkdir()
    derived_db = derived_formal / "owners.sqlite3"
    create_formal_db(derived_db)
    derived_lock = derived_formal / "deployment-admission.lock"
    derived_lock.write_bytes(b"DERIVED-DEFAULT-LOCK\n")
    derived_lock.chmod(0o644)
    ddata, dmode = derived_lock.read_bytes(), stat.S_IMODE(derived_lock.stat().st_mode)
    os.symlink(str(derived_lock), str(derived_root / "preview-slots.lock"))
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(derived_root),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(derived_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": None})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_unchanged(derived_lock, ddata, dmode)

    # 7) Hardlinked preview ledger target is the formal deployment lock.
    hl_ledger_root = tmp_path / "hard-ledger-formal-lock"
    hl_ledger_root.mkdir()
    hl_formal = tmp_path / "hard-ledger-formal"
    hl_formal.mkdir()
    hl_db = hl_formal / "owners.sqlite3"
    create_formal_db(hl_db)
    hl_lock = hl_formal / "deployment-admission.lock"
    hl_lock.write_bytes(b"HARD-LEDGER-FORMAL-LOCK\n")
    hl_lock.chmod(0o644)
    hldata, hlmode = hl_lock.read_bytes(), stat.S_IMODE(hl_lock.stat().st_mode)
    os.link(str(hl_lock), str(hl_ledger_root / "preview-slots.sqlite3"))
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(hl_ledger_root),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(hl_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(hl_lock)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_unchanged(hl_lock, hldata, hlmode)


def test_stop_invalid_preview_ledger_still_stops_owned_processes(harness, tmp_path):
    repo = make_repo(harness["authorized"], "stop-invalid-ledger",
                     {"label.txt": "sil"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    cp = cli(harness, "look", sid)
    assert cp.returncode == 0
    st0 = read_state(harness, sid)
    pids = [p["pid"] for p in st0["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    ledger = harness["state"] / "preview-slots.sqlite3"
    assert ledger.is_file()
    ledger.unlink()
    for suffix in ("-wal", "-shm"):
        extra = Path(str(ledger) + suffix)
        if extra.exists():
            extra.unlink()
    create_formal_db(ledger)
    ledger.chmod(0o644)
    lbytes = ledger.read_bytes()
    lmode = stat.S_IMODE(ledger.stat().st_mode)
    lmtime = ledger.stat().st_mtime_ns
    cp = cli(harness, "stop", sid)
    env = parse_single(cp)
    assert cp.returncode == 0 and env["ok"] is True
    assert env["status"] == "stopped"
    res = env["result"]
    assert res["stopped"] is True and res["residual_processes"] == []
    assert res["ledger_cleanup_ok"] is False
    assert res["ledger_refusal"]["code"] == "config_invalid"
    assert all(not pid_alive(p) for p in pids)
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "stopped"
    assert st["runtime"]["processes"] == []
    assert not st["runtime"].get("residual_unconfirmed")
    assert ledger.read_bytes() == lbytes
    assert stat.S_IMODE(ledger.stat().st_mode) == lmode
    assert ledger.stat().st_mtime_ns == lmtime
    conn = sqlite3.connect(ledger)
    try:
        tabs = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert tabs == {"render_owners"}
    # Repeated stop remains idempotent and still never mutates the ledger.
    cp = cli(harness, "stop", sid)
    env2 = parse_single(cp)
    assert cp.returncode == 0 and env2["ok"] is True
    assert env2["result"]["already_stopped"] is True
    assert env2["result"]["ledger_cleanup_ok"] is False
    assert ledger.read_bytes() == lbytes
    assert stat.S_IMODE(ledger.stat().st_mode) == lmode
    assert ledger.stat().st_mtime_ns == lmtime

    # Corrupt non-SQLite regular ledger also must not block owned cleanup.
    sid2, _ = start_session(harness, repo)
    st1 = read_state(harness, sid2)
    pids2 = [p["pid"] for p in st1["runtime"]["processes"]]
    assert pids2 and all(pid_alive(p) for p in pids2)
    ledger.write_bytes(b"not a sqlite database\n")
    ledger.chmod(0o644)
    cbytes = ledger.read_bytes()
    cmode = stat.S_IMODE(ledger.stat().st_mode)
    cp = cli(harness, "stop", sid2)
    env3 = parse_single(cp)
    assert cp.returncode == 0 and env3["ok"] is True
    assert env3["result"]["stopped"] is True
    assert env3["result"]["ledger_cleanup_ok"] is False
    assert env3["result"]["ledger_refusal"]["code"] == "config_invalid"
    assert all(not pid_alive(p) for p in pids2)
    assert read_state(harness, sid2)["runtime"]["state"] == "stopped"
    assert ledger.read_bytes() == cbytes
    assert stat.S_IMODE(ledger.stat().st_mode) == cmode


def test_observation_runtime_death_preserves_concurrent_evidence_sequence(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "seq-death", {"label.txt": "seq"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    shots_before = len(evidence_shots(harness, sid))
    real_stop = sess.HeartbeatThread.stop
    fired = {"n": 0}

    def stop_advance_then_die(self):
        real_stop(self)
        if fired["n"] == 0:
            fired["n"] += 1
            with sess.session_lock(sd):
                cur = json.loads((sd / "state.json").read_text())
                cur["evidence_seq"] = 3
                sess.save_state(sd, cur)
            cur = json.loads((sd / "state.json").read_text())
            sess.stop_runtime(cfg, cur["runtime"], "simulated_death",
                              session_dir=sd, session_id=sid,
                              display=(cur["runtime"] or {}).get("display"))

    monkeypatch.setattr(sess.HeartbeatThread, "stop", stop_advance_then_die)
    ctx = sess.CommandContext(cfg, "look")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_look(ctx, SimpleNamespace(session_id=sid, timeout=None))
    monkeypatch.setattr(sess.HeartbeatThread, "stop", real_stop)
    assert fired["n"] == 1
    assert ei.value.code == "runtime_absent"
    assert len(evidence_shots(harness, sid)) == shots_before
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "stopped"
    assert st["evidence_seq"] == 3
    rows = read_slots(harness)
    assert all(r["status"] != "active" for r in rows)


def test_preview_ledger_formal_table_detection_is_case_insensitive(
        tmp_path, harness, monkeypatch):
    from dataclasses import replace
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.slots import SlotLedger

    cfg = _inproc_cfg(monkeypatch, harness)
    real_connect = sqlite3.connect
    for i, table in enumerate(("RENDER_OWNERS", "Render_Owners",
                               "render_owners")):
        root = tmp_path / f"case-ledger-{i}"
        root.mkdir()
        db = root / "preview-slots.sqlite3"
        conn = real_connect(db)
        try:
            conn.executescript(f'CREATE TABLE "{table}" (owner_id TEXT PRIMARY KEY)')
            conn.commit()
        finally:
            conn.close()
        db.chmod(0o644)
        data = db.read_bytes()
        mode = stat.S_IMODE(db.stat().st_mode)
        cfgc = replace(cfg, state_root=root)
        with pytest.raises(PreviewError) as ei:
            SlotLedger(cfgc).acquire(
                session_id="dp_" + "6" * 16, generation=1, action="look",
                timeout=1, cancel_check=lambda: False,
                formal_check=lambda: {"formal_demand": False})
        assert ei.value.code == "config_invalid"
        assert db.read_bytes() == data
        assert stat.S_IMODE(db.stat().st_mode) == mode
        conn = real_connect(db)
        try:
            tabs = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        assert tabs == {table}

    # In-memory substitutes with mixed-case formal table names.
    for i, table in enumerate(("RENDER_OWNERS", "Render_Owners")):
        uri = f"file:case_mem_probe_{i}?mode=memory&cache=shared"
        keeper = real_connect(uri, uri=True)
        keeper.row_factory = sqlite3.Row
        keeper.executescript(f'CREATE TABLE "{table}" (owner_id TEXT PRIMARY KEY)')
        keeper.commit()
        root = tmp_path / f"case-mem-{i}"
        root.mkdir()
        cfgc = replace(cfg, state_root=root)

        def fake_connect(*a, _uri=uri, **kw):
            return real_connect(_uri, uri=True)

        monkeypatch.setattr(slots_mod.sqlite3, "connect", fake_connect)
        try:
            with pytest.raises(PreviewError) as ei2:
                SlotLedger(cfgc).acquire(
                    session_id="dp_" + "7" * 16, generation=1, action="look",
                    timeout=1, cancel_check=lambda: False,
                    formal_check=lambda: {"formal_demand": False})
        finally:
            monkeypatch.setattr(slots_mod.sqlite3, "connect", real_connect)
            tabs2 = {r[0] for r in keeper.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            keeper.close()
        assert ei2.value.code == "config_invalid"
        assert tabs2 == {table}


def test_preview_aux_and_sidecar_paths_never_alias_formal_lock(
        tmp_path, harness, monkeypatch):
    from dataclasses import replace
    from aitelier.dev_preview import config as cfgmod
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.slots import SlotLedger

    base = _inproc_cfg(monkeypatch, harness)
    for k, v in harness["env"].items():
        monkeypatch.setenv(k, str(v))

    def no_open_unchanged(target: Path, data: bytes, mode: int, mtime: int):
        opened = []
        real_open = os.open

        def spy(path, flags, *a, **kw):
            if os.path.abspath(str(path)) == os.path.abspath(str(target)):
                opened.append(str(path))
            return real_open(path, flags, *a, **kw)

        monkeypatch.setattr(os, "open", spy)
        try:
            with pytest.raises(PreviewError) as ei:
                cfgmod.load_config()
        finally:
            monkeypatch.setattr(os, "open", real_open)
        assert ei.value.code == "config_invalid"
        assert ei.value.blocked_by == "not_authorized"
        assert opened == []
        assert target.read_bytes() == data
        assert stat.S_IMODE(target.stat().st_mode) == mode
        assert target.stat().st_mtime_ns == mtime

    # Deployment lock configured as ledger SQLite aux path (-journal/-wal/-shm).
    for idx, suffix in enumerate(("-journal", "-wal", "-shm")):
        root = tmp_path / f"aux-journal-{idx}"
        root.mkdir()
        lock_path = Path(str(root / "preview-slots.sqlite3") + suffix)
        lock_path.write_bytes(f"FORMAL-AUX-LOCK-{suffix}\n".encode())
        lock_path.chmod(0o644)
        data, mode = lock_path.read_bytes(), stat.S_IMODE(lock_path.stat().st_mode)
        mtime = lock_path.stat().st_mtime_ns
        monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(root))
        monkeypatch.setenv("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK", str(lock_path))
        no_open_unchanged(lock_path, data, mode, mtime)
        cfg_bad = replace(base, state_root=root, deployment_lock=lock_path)
        opened = []
        real_open = os.open

        def spy2(path, flags, *a, **kw):
            if os.path.abspath(str(path)) == os.path.abspath(str(lock_path)):
                opened.append(str(path))
            return real_open(path, flags, *a, **kw)

        monkeypatch.setattr(os, "open", spy2)
        try:
            with pytest.raises(PreviewError) as eia:
                SlotLedger(cfg_bad).acquire(
                    session_id="dp_" + "8" * 16, generation=1, action="look",
                    timeout=1, cancel_check=lambda: False,
                    formal_check=lambda: {"formal_demand": False})
        finally:
            monkeypatch.setattr(os, "open", real_open)
        assert eia.value.code == "config_invalid"
        assert opened == []
        assert lock_path.read_bytes() == data
        assert stat.S_IMODE(lock_path.stat().st_mode) == mode
        assert lock_path.stat().st_mtime_ns == mtime
        cp = cli(harness, "health", env_override={
            "AITELIER_DEV_PREVIEW_STATE_ROOT": str(root),
            "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(lock_path)})
        env = parse_single(cp)
        assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
        assert lock_path.read_bytes() == data
        assert stat.S_IMODE(lock_path.stat().st_mode) == mode
        assert lock_path.stat().st_mtime_ns == mtime

    # Deployment lock configured as fence lock sidecar path.
    froot = tmp_path / "fence-sidecar-root"
    froot.mkdir()
    flock = froot / "preview-slots.lock-wal"
    flock.write_bytes(b"FORMAL-FENCE-SIDECAR\n")
    flock.chmod(0o644)
    fdata, fmode = flock.read_bytes(), stat.S_IMODE(flock.stat().st_mode)
    fmtime = flock.stat().st_mtime_ns
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(froot))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK", str(flock))
    no_open_unchanged(flock, fdata, fmode, fmtime)

    # Existing aux path symlinked to a formal lock outside state_root.
    sroot = tmp_path / "aux-symlink-root"
    sroot.mkdir()
    ext_lock = tmp_path / "external-formal-lock"
    ext_lock.write_bytes(b"EXTERNAL-FORMAL-LOCK\n")
    ext_lock.chmod(0o644)
    edata, emode = ext_lock.read_bytes(), stat.S_IMODE(ext_lock.stat().st_mode)
    emtime = ext_lock.stat().st_mtime_ns
    os.symlink(str(ext_lock), str(sroot / "preview-slots.sqlite3-journal"))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(sroot))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK", str(ext_lock))
    no_open_unchanged(ext_lock, edata, emode, emtime)

    # Formal owners database configured as an auxiliary path.
    oroot = tmp_path / "owners-aux-root"
    oroot.mkdir()
    owners_aux = Path(str(oroot / "preview-slots.sqlite3") + "-shm")
    create_formal_db(owners_aux)
    owners_aux.chmod(0o644)
    odata, omode = owners_aux.read_bytes(), stat.S_IMODE(owners_aux.stat().st_mode)
    omtime = owners_aux.stat().st_mtime_ns
    other_lock = tmp_path / "other-deploy.lock"
    other_lock.write_bytes(b"OTHER-LOCK")
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(oroot))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB", str(owners_aux))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK", str(other_lock))
    no_open_unchanged(owners_aux, odata, omode, omtime)


def _write_mixed_case_formal_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(FORMAL_SCHEMA.replace("render_owners", "Render_Owners"))
        conn.commit()
    finally:
        conn.close()


def test_cli_stop_succeeds_for_invalid_preview_ledger_path_shapes(harness, tmp_path):
    repo = make_repo(harness["authorized"], "stop-ledger-shapes",
                     {"label.txt": "shapes"})
    ledger = harness["state"] / "preview-slots.sqlite3"

    def start_running():
        sid, _ = start_session(harness, repo)
        st = read_state(harness, sid)
        pids = [p["pid"] for p in st["runtime"]["processes"]]
        assert pids and all(pid_alive(p) for p in pids)
        return sid, pids

    def assert_stop_ok(sid, pids):
        cp = cli(harness, "stop", sid)
        env = parse_single(cp)
        assert cp.returncode == 0 and env["ok"] is True
        assert env["status"] == "stopped"
        assert env["result"]["stopped"] is True
        assert env["result"]["residual_processes"] == []
        assert env["result"]["ledger_cleanup_ok"] is False
        assert env["result"]["ledger_refusal"]["code"] == "config_invalid"
        assert all(not pid_alive(p) for p in pids)
        st = read_state(harness, sid)
        assert st["runtime"]["state"] == "stopped"
        assert st["runtime"]["processes"] == []

    # 1) Directory at preview ledger path.
    sid, pids = start_running()
    if ledger.exists() or ledger.is_symlink():
        if ledger.is_dir() and not ledger.is_symlink():
            shutil.rmtree(ledger)
        else:
            ledger.unlink()
    ledger.mkdir()
    ledger.chmod(0o700)
    dmode = stat.S_IMODE(ledger.stat().st_mode)
    dmtime = ledger.stat().st_mtime_ns
    cp = cli(harness, "health")
    assert cp.returncode != 0 and parse_single(cp)["refusal"]["code"] == "config_invalid"
    assert_stop_ok(sid, pids)
    assert ledger.is_dir() and not ledger.is_symlink()
    assert stat.S_IMODE(ledger.stat().st_mode) == dmode
    assert ledger.stat().st_mtime_ns == dmtime
    shutil.rmtree(ledger)

    # 2) Symlink at preview ledger path.
    sid, pids = start_running()
    if ledger.exists() or ledger.is_symlink():
        if ledger.is_dir() and not ledger.is_symlink():
            shutil.rmtree(ledger)
        else:
            ledger.unlink()
    target = tmp_path / "ledger-symlink-target"
    target.write_bytes(b"SYMLINK-TARGET-DATA\n")
    target.chmod(0o644)
    tdata, tmode = target.read_bytes(), stat.S_IMODE(target.stat().st_mode)
    tmtime = target.stat().st_mtime_ns
    os.symlink(str(target), str(ledger))
    cp = cli(harness, "health")
    assert cp.returncode != 0 and parse_single(cp)["refusal"]["code"] == "config_invalid"
    assert_stop_ok(sid, pids)
    assert ledger.is_symlink() and os.readlink(str(ledger)) == str(target)
    assert target.read_bytes() == tdata
    assert stat.S_IMODE(target.stat().st_mode) == tmode
    assert target.stat().st_mtime_ns == tmtime
    ledger.unlink()

    # 3) Hardlinked regular file at preview ledger path.
    sid, pids = start_running()
    if ledger.exists() or ledger.is_symlink():
        if ledger.is_dir() and not ledger.is_symlink():
            shutil.rmtree(ledger)
        else:
            ledger.unlink()
    target2 = tmp_path / "ledger-hardlink-target"
    target2.write_bytes(b"HARDLINK-TARGET-DATA\n")
    target2.chmod(0o644)
    hdata, hmode = target2.read_bytes(), stat.S_IMODE(target2.stat().st_mode)
    hmtime = target2.stat().st_mtime_ns
    os.link(str(target2), str(ledger))
    cp = cli(harness, "health")
    assert cp.returncode != 0 and parse_single(cp)["refusal"]["code"] == "config_invalid"
    assert_stop_ok(sid, pids)
    assert ledger.stat().st_ino == target2.stat().st_ino
    assert target2.read_bytes() == hdata
    assert stat.S_IMODE(target2.stat().st_mode) == hmode
    assert target2.stat().st_mtime_ns == hmtime
    ledger.unlink()


def test_explicit_formal_park_ledger_failure_persists_stop_and_restores(
        harness):
    repo = make_repo(harness["authorized"], "formal-park-ledger",
                     {"label.txt": "fp"})
    sid, _ = start_session(harness, repo)
    st0 = read_state(harness, sid)
    pids = [p["pid"] for p in st0["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    ledger = harness["state"] / "preview-slots.sqlite3"
    if ledger.exists():
        ledger.unlink()
    for suffix in ("-journal", "-wal", "-shm"):
        p = Path(str(ledger) + suffix)
        if p.exists():
            p.unlink()
    _write_mixed_case_formal_db(ledger)
    ledger.chmod(0o644)
    ldata = ledger.read_bytes()
    lmode = stat.S_IMODE(ledger.stat().st_mode)
    lmtime = ledger.stat().st_mtime_ns
    formal_insert(harness["owners_db"], "active", owner_id="formal-park-ledger")
    cp = cli(harness, "look", sid)
    parked = parse_single(cp)
    assert cp.returncode != 0 and parked["status"] == "parked"
    assert parked["refusal"]["blocked_by"] == "formal_render_owner"
    assert all(not pid_alive(p) for p in pids)
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "parked"
    assert st["runtime"]["processes"] == []
    assert st.get("ledger_cleanup_ok") is False
    assert st.get("ledger_refusal", {}).get("code") == "config_invalid"
    assert ledger.read_bytes() == ldata
    assert stat.S_IMODE(ledger.stat().st_mode) == lmode
    assert ledger.stat().st_mtime_ns == lmtime
    formal_clear(harness["owners_db"])
    ledger.unlink()
    cp = cli(harness, "look", sid)
    restored = parse_single(cp)
    assert cp.returncode == 0 and restored["ok"] is True
    assert restored["runtime"]["verified"] is True
    assert restored["source"]["generation"] == 1
    assert restored["evidence"]["state_snapshot"]["label"] == "fp"
    st2 = read_state(harness, sid)
    assert st2["runtime"]["state"] == "running"
    assert any(pid_alive(p["pid"]) for p in st2["runtime"]["processes"])


def test_watcher_formal_park_ledger_failure_persists_stop_and_restores(
        harness):
    repo = make_repo(harness["authorized"], "watcher-park-ledger",
                     {"label.txt": "wp"})
    sid, _ = start_session(harness, repo)
    st0 = read_state(harness, sid)
    pids = [p["pid"] for p in st0["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    ledger = harness["state"] / "preview-slots.sqlite3"
    if ledger.exists():
        ledger.unlink()
    for suffix in ("-journal", "-wal", "-shm"):
        p = Path(str(ledger) + suffix)
        if p.exists():
            p.unlink()
    _write_mixed_case_formal_db(ledger)
    ledger.chmod(0o644)
    ldata = ledger.read_bytes()
    lmode = stat.S_IMODE(ledger.stat().st_mode)
    lmtime = ledger.stat().st_mtime_ns
    formal_insert(harness["owners_db"], "active", owner_id="formal-watch-ledger")
    wait_until(lambda: read_state(harness, sid)["runtime"]["state"] == "parked",
               timeout=15)
    wait_until(lambda: all(not pid_alive(p) for p in pids), timeout=12)
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "parked"
    assert st["runtime"]["processes"] == []
    assert st.get("ledger_cleanup_ok") is False
    assert st.get("ledger_refusal", {}).get("code") == "config_invalid"
    assert int(st["generation"]) == 1
    assert ledger.read_bytes() == ldata
    assert stat.S_IMODE(ledger.stat().st_mode) == lmode
    assert ledger.stat().st_mtime_ns == lmtime
    formal_clear(harness["owners_db"])
    ledger.unlink()
    cp = cli(harness, "look", sid)
    restored = parse_single(cp)
    assert cp.returncode == 0 and restored["ok"] is True
    assert restored["runtime"]["verified"] is True
    assert restored["source"]["generation"] == 1
    assert restored["evidence"]["state_snapshot"]["label"] == "wp"
    st2 = read_state(harness, sid)
    assert st2["runtime"]["state"] == "running"
    assert any(pid_alive(p["pid"]) for p in st2["runtime"]["processes"])


def test_stop_save_failure_still_attempts_ledger_cleanup(harness, monkeypatch):
    import errno
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "stop-enospc",
                     {"label.txt": "enospc"})
    sid, _ = start_session(harness, repo)
    st0 = read_state(harness, sid)
    pids = [p["pid"] for p in st0["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    ctx = sess.CommandContext(cfg, "stop")
    calls = {"release": 0, "clear": 0}
    real_rel = ctx.ledger.release_session_slots
    real_clr = ctx.ledger.clear_session_queue

    def spy_rel(*a, **kw):
        calls["release"] += 1
        return real_rel(*a, **kw)

    def spy_clr(*a, **kw):
        calls["clear"] += 1
        return real_clr(*a, **kw)

    monkeypatch.setattr(ctx.ledger, "release_session_slots", spy_rel)
    monkeypatch.setattr(ctx.ledger, "clear_session_queue", spy_clr)
    real_save = sess.save_state

    def fail_save(sdir, session):
        raise OSError(errno.ENOSPC, "injected ENOSPC during stop save")

    monkeypatch.setattr(sess, "save_state", fail_save)
    with pytest.raises(OSError) as ei:
        sess.cmd_stop(ctx, SimpleNamespace(session_id=sid))
    assert ei.value.errno == errno.ENOSPC
    assert calls == {"release": 1, "clear": 1}
    assert all(not pid_alive(p) for p in pids)
    assert all(r["status"] != "active" for r in read_slots(harness))
    # Restore save and persist final stopped state for clean fixture teardown.
    monkeypatch.setattr(sess, "save_state", real_save)
    cp = cli(harness, "stop", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True


def test_health_reports_ledger_errors_instead_of_zero_counts(harness, tmp_path):
    root = tmp_path / "health-formal-ledger"
    root.mkdir()
    ledger = root / "preview-slots.sqlite3"
    _write_mixed_case_formal_db(ledger)
    ledger.chmod(0o644)
    data = ledger.read_bytes()
    mode = stat.S_IMODE(ledger.stat().st_mode)
    mtime = ledger.stat().st_mtime_ns
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(root)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "config_invalid"
    assert env["result"]["ledger_error"]["code"] == "config_invalid"
    assert "slots" not in env["result"]
    assert ledger.read_bytes() == data
    assert stat.S_IMODE(ledger.stat().st_mode) == mode
    assert ledger.stat().st_mtime_ns == mtime

    root2 = tmp_path / "health-corrupt-ledger"
    root2.mkdir()
    ledger2 = root2 / "preview-slots.sqlite3"
    ledger2.write_bytes(b"not a sqlite ledger\n")
    ledger2.chmod(0o644)
    data2 = ledger2.read_bytes()
    mode2 = stat.S_IMODE(ledger2.stat().st_mode)
    mtime2 = ledger2.stat().st_mtime_ns
    cp2 = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(root2)})
    env2 = parse_single(cp2)
    assert cp2.returncode != 0 and env2["ok"] is False
    assert env2["refusal"]["code"] == "ledger_unreadable"
    assert env2["result"]["ledger_error"]["code"] == "ledger_unreadable"
    assert "slots" not in env2["result"]
    assert ledger2.read_bytes() == data2
    assert stat.S_IMODE(ledger2.stat().st_mode) == mode2
    assert ledger2.stat().st_mtime_ns == mtime2


def test_preview_paths_never_alias_render_effect_lock(
        harness, monkeypatch, tmp_path):
    from dataclasses import replace
    from aitelier.dev_preview import config as cfgmod
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError
    from aitelier.dev_preview.slots import SlotLedger

    base = _inproc_cfg(monkeypatch, harness)
    for k, v in harness["env"].items():
        monkeypatch.setenv(k, str(v))

    def expect_refusal_and_untouched(cfg_env, cfg_bad, target: Path):
        data = target.read_bytes()
        mode = stat.S_IMODE(target.stat().st_mode)
        mtime = target.stat().st_mtime_ns
        for k, v in cfg_env.items():
            if v is None:
                monkeypatch.delenv(k, raising=False)
            else:
                monkeypatch.setenv(k, str(v))

        def no_open_or_flock(call_fn):
            opened = []
            flock_calls = []
            real_open = os.open
            real_flock = slots_mod.fcntl.flock

            def spy_open(path, flags, *a, **kw):
                if os.path.abspath(str(path)) == os.path.abspath(str(target)):
                    opened.append(str(path))
                return real_open(path, flags, *a, **kw)

            def spy_flock(fd, op):
                flock_calls.append((fd, op))
                return real_flock(fd, op)

            monkeypatch.setattr(os, "open", spy_open)
            monkeypatch.setattr(slots_mod.fcntl, "flock", spy_flock)
            try:
                with pytest.raises(PreviewError) as ei:
                    call_fn()
            finally:
                monkeypatch.setattr(os, "open", real_open)
                monkeypatch.setattr(slots_mod.fcntl, "flock", real_flock)
            assert ei.value.code == "config_invalid"
            assert ei.value.blocked_by == "not_authorized"
            assert opened == [] and flock_calls == []

        no_open_or_flock(cfgmod.load_config)
        no_open_or_flock(lambda: SlotLedger(cfg_bad).acquire(
            session_id="dp_" + "9" * 16, generation=1, action="look",
            timeout=1, cancel_check=lambda: False,
            formal_check=lambda: {"formal_demand": False}))
        cp = cli(harness, "health", env_override=dict(cfg_env))
        env = parse_single(cp)
        assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
        assert target.read_bytes() == data
        assert stat.S_IMODE(target.stat().st_mode) == mode
        assert target.stat().st_mtime_ns == mtime

    # 1) Explicit GODOT_RENDER_EFFECT_LOCK configured as preview fence path.
    root = tmp_path / "render-effect-as-fence"
    root.mkdir()
    fence_lock = root / "preview-slots.lock"
    fence_lock.write_bytes(b"FORMAL-RENDER-EFFECT-LOCK\n")
    fence_lock.chmod(0o644)
    env1 = {
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(root),
        "GODOT_RENDER_EFFECT_LOCK": str(fence_lock),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(harness["owners_db"]),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(harness["lock"]),
    }
    expect_refusal_and_untouched(
        env1, replace(base, state_root=root, render_effect_lock=fence_lock),
        fence_lock)

    # 2) Explicit render-effect lock configured as preview ledger path.
    lroot = tmp_path / "render-effect-as-ledger"
    lroot.mkdir()
    ledger_lock = lroot / "preview-slots.sqlite3"
    ledger_lock.write_bytes(b"FORMAL-RENDER-EFFECT-LEDGER\n")
    ledger_lock.chmod(0o644)
    env2 = {
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(lroot),
        "GODOT_RENDER_EFFECT_LOCK": str(ledger_lock),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(harness["owners_db"]),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(harness["lock"]),
    }
    expect_refusal_and_untouched(
        env2, replace(base, state_root=lroot, render_effect_lock=ledger_lock),
        ledger_lock)

    # 3) Explicit render-effect lock configured as each SQLite aux path.
    for i, suffix in enumerate(("-journal", "-wal", "-shm")):
        aroot = tmp_path / f"render-effect-as-aux-{i}"
        aroot.mkdir()
        aux_lock = Path(str(aroot / "preview-slots.sqlite3") + suffix)
        aux_lock.write_bytes(f"FORMAL-RENDER-EFFECT-{suffix}\n".encode())
        aux_lock.chmod(0o644)
        env_aux = {
            "AITELIER_DEV_PREVIEW_STATE_ROOT": str(aroot),
            "GODOT_RENDER_EFFECT_LOCK": str(aux_lock),
            "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(harness["owners_db"]),
            "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(harness["lock"]),
        }
        expect_refusal_and_untouched(
            env_aux,
            replace(base, state_root=aroot, render_effect_lock=aux_lock),
            aux_lock)

    # 4) Derived default Path(formal_owners_db).with_name("render-effect.lock")
    # aliased by preview fence symlink and preview ledger aux symlink.
    formal_root = tmp_path / "render-derived-formal"
    formal_root.mkdir()
    formal_db = formal_root / "owners.sqlite3"
    create_formal_db(formal_db)
    formal_lock = formal_root / "deployment-admission.lock"
    formal_lock.write_bytes(b"FORMAL-DEPLOY-LOCK\n")
    derived_render = formal_root / "render-effect.lock"
    derived_render.write_bytes(b"DERIVED-RENDER-EFFECT-LOCK\n")
    derived_render.chmod(0o644)

    dr_root = tmp_path / "render-derived-fence-state"
    dr_root.mkdir()
    os.symlink(str(derived_render), str(dr_root / "preview-slots.lock"))
    env_drv = {
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(dr_root),
        "GODOT_RENDER_EFFECT_LOCK": None,
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(formal_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(formal_lock),
    }
    expect_refusal_and_untouched(
        env_drv,
        replace(base, state_root=dr_root, formal_owners_db=formal_db,
                deployment_lock=formal_lock, render_effect_lock=None),
        derived_render)

    dra_root = tmp_path / "render-derived-aux-state"
    dra_root.mkdir()
    os.symlink(str(derived_render),
               str(dra_root / "preview-slots.sqlite3-journal"))
    env_dra = {
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(dra_root),
        "GODOT_RENDER_EFFECT_LOCK": None,
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(formal_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(formal_lock),
    }
    expect_refusal_and_untouched(
        env_dra,
        replace(base, state_root=dra_root, formal_owners_db=formal_db,
                deployment_lock=formal_lock, render_effect_lock=None),
        derived_render)


def test_park_session_enospc_save_still_attempts_ledger_cleanup(
        harness, monkeypatch):
    import errno
    from aitelier.dev_preview import session as sess

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "park-enospc",
                     {"label.txt": "pen"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    assert cli(harness, "look", sid).returncode == 0
    pids = [p["pid"] for p in read_state(harness, sid)["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    ledger = sess.SlotLedger(cfg)
    calls = {"release": 0, "clear": 0}
    real_rel = ledger.release_session_slots
    real_clr = ledger.clear_session_queue

    def spy_rel(*a, **kw):
        calls["release"] += 1
        return real_rel(*a, **kw)

    def spy_clr(*a, **kw):
        calls["clear"] += 1
        return real_clr(*a, **kw)

    monkeypatch.setattr(ledger, "release_session_slots", spy_rel)
    monkeypatch.setattr(ledger, "clear_session_queue", spy_clr)
    real_save = sess.save_state

    def fail_save(sdir, session):
        raise OSError(errno.ENOSPC, "injected park ENOSPC")

    monkeypatch.setattr(sess, "save_state", fail_save)
    formal = {"formal_demand": True, "blocked_by": "formal_render_owner",
              "owner_kind": "active", "owner_id": "formal-enospc",
              "detail": "formal demand for park ENOSPC test"}
    with pytest.raises(OSError) as ei:
        sess.park_session(cfg, ledger, read_state(harness, sid), sd, formal)
    assert ei.value.errno == errno.ENOSPC
    assert calls == {"release": 1, "clear": 1}
    assert all(not pid_alive(p) for p in pids)
    monkeypatch.setattr(sess, "save_state", real_save)
    cp = cli(harness, "stop", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True


def test_watcher_formal_park_enospc_save_still_attempts_ledger_cleanup(
        harness, monkeypatch):
    import errno
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import slots as slots_mod

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "watch-enospc",
                     {"label.txt": "wen"})
    sid, _ = start_session(harness, repo)
    st0 = read_state(harness, sid)
    pids = [p["pid"] for p in st0["runtime"]["processes"]]
    assert pids and all(pid_alive(p) for p in pids)
    watcher_pid = next(p["pid"] for p in st0["runtime"]["processes"]
                       if p["role"] == "watcher")
    assert cli(harness, "look", sid).returncode == 0
    token = "watcher-enospc-test-token-123456"
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_WATCH_TOKEN", token)
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE",
                       str(time.monotonic() + 5.0))
    ack_rfd, ack_wfd = os.pipe()
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_REGISTRATION_FD", str(ack_wfd))
    calls = {"release": 0, "clear": 0}
    orig_rel = slots_mod.SlotLedger.release_session_slots
    orig_clr = slots_mod.SlotLedger.clear_session_queue

    def spy_rel(self, *a, **kw):
        calls["release"] += 1
        return orig_rel(self, *a, **kw)

    def spy_clr(self, *a, **kw):
        calls["clear"] += 1
        return orig_clr(self, *a, **kw)

    monkeypatch.setattr(slots_mod.SlotLedger, "release_session_slots", spy_rel)
    monkeypatch.setattr(slots_mod.SlotLedger, "clear_session_queue", spy_clr)
    monkeypatch.setattr(sess, "_watch_load_registered",
                        lambda cfg_, sid_, token_: read_state(harness, sid))
    monkeypatch.setattr(sess, "_watch_record_matches",
                        lambda rec, cfg_, sid_, token_: True)
    formal = {"formal_demand": True, "blocked_by": "formal_render_owner",
              "owner_kind": "active", "owner_id": "formal-watch-enospc",
              "detail": "formal demand for watcher ENOSPC test"}
    monkeypatch.setattr(sess, "check_formal_demand", lambda cfg_: formal)
    save_attempts = []

    def fail_save(sdir, session):
        save_attempts.append(1)
        raise OSError(errno.ENOSPC, "injected watcher ENOSPC")

    monkeypatch.setattr(sess, "save_state", fail_save)
    class StopWatchLoop(BaseException):
        pass
    real_sleep = time.sleep

    def stop_sleep(_sec):
        if save_attempts:
            raise StopWatchLoop()
        return real_sleep(_sec)

    monkeypatch.setattr(sess.time, "sleep", stop_sleep)
    try:
        with pytest.raises(StopWatchLoop):
            sess.watch_main([sid])
    finally:
        monkeypatch.setattr(sess.time, "sleep", real_sleep)
        os.close(ack_rfd)
    assert save_attempts
    assert calls == {"release": 1, "clear": 1}
    assert all(not pid_alive(p) for p in pids if p != watcher_pid)
    cp = cli(harness, "stop", sid)
    assert cp.returncode == 0 and parse_single(cp)["ok"] is True


def test_health_rejects_incompatible_ledger_schema(harness, tmp_path):
    root = tmp_path / "health-bad-schema"
    root.mkdir()
    ledger = root / "preview-slots.sqlite3"
    conn = sqlite3.connect(ledger)
    try:
        conn.executescript(
            "CREATE TABLE slots (slot_id INTEGER PRIMARY KEY);"
            "CREATE TABLE queue (id INTEGER PRIMARY KEY);")
        conn.commit()
    finally:
        conn.close()
    ledger.chmod(0o644)
    data = ledger.read_bytes()
    mode = stat.S_IMODE(ledger.stat().st_mode)
    mtime = ledger.stat().st_mtime_ns
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(root)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "ledger_schema_invalid"
    assert env["result"]["ledger_error"]["code"] == "ledger_schema_invalid"
    assert "slots" not in env["result"]
    assert ledger.read_bytes() == data
    assert stat.S_IMODE(ledger.stat().st_mode) == mode
    assert ledger.stat().st_mtime_ns == mtime


def test_watcher_env_replays_explicit_render_lock_with_invalid_unused_default(
        harness, tmp_path):
    repo = make_repo(harness["authorized"], "watcher-render-env",
                     {"label.txt": "wre"})
    formal_root = tmp_path / "watcher-render-formal"
    formal_root.mkdir()
    formal_db = formal_root / "owners.sqlite3"
    create_formal_db(formal_db)
    formal_lock = formal_root / "deployment-admission.lock"
    formal_lock.write_bytes(b"WATCHER-FORMAL-DEPLOY-LOCK\n")
    active_lock = tmp_path / "other-active-render.lock"
    active_lock.write_bytes(b"ACTIVE-RENDER-EFFECT-LOCK\n")
    # The unused derived default render-effect lock is an invalid directory.
    (formal_root / "render-effect.lock").mkdir()
    override = {
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": None,
        "GODOT_LIFECYCLE_DB": str(formal_db),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": None,
        "GODOT_DEPLOYMENT_LOCK": str(formal_lock),
        "GODOT_RENDER_EFFECT_LOCK": str(active_lock),
    }
    sid, _ = start_session(harness, repo, **override)
    st = read_state(harness, sid)
    watcher = next(p for p in st["runtime"]["processes"]
                   if p["role"] == "watcher")
    watcher_pid = watcher["pid"]
    assert pid_alive(watcher_pid)
    raw = Path(f"/proc/{watcher_pid}/environ").read_bytes()
    wenv = {}
    for part in raw.split(b"\x00"):
        if b"=" in part:
            k, v = part.split(b"=", 1)
            wenv[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    assert wenv.get("GODOT_RENDER_EFFECT_LOCK") == str(active_lock)
    assert wenv.get("GODOT_LIFECYCLE_DB") == str(formal_db)
    assert wenv.get("GODOT_DEPLOYMENT_LOCK") == str(formal_lock)
    assert wenv.get("AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB") == str(formal_db)
    assert wenv.get("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK") == str(formal_lock)
    # Replay the generated watcher environment in a fresh process: config
    # loading must succeed and resolve the explicit overrides, never the
    # invalid unused default render-effect directory.
    cp = subprocess.run(
        [sys.executable, "-c",
         "from aitelier.dev_preview.config import load_config; "
         "c = load_config(); print(str(c.render_effect_lock)); "
         "print(str(c.formal_owners_db)); print(str(c.deployment_lock))"],
        cwd=str(REPO_ROOT), env=wenv, capture_output=True, text=True,
        timeout=30)
    assert cp.returncode == 0, (cp.returncode, cp.stdout, cp.stderr)
    assert cp.stdout.strip().splitlines()[:3] == [
        str(active_lock), str(formal_db), str(formal_lock)]
    # The live watcher reaches its formal-demand check and parks the session.
    formal_insert(formal_db, "active", owner_id="formal-watcher-render")
    wait_until(lambda: read_state(harness, sid)["runtime"]["state"] == "parked",
               timeout=8)
    wait_until(lambda: not pid_alive(watcher_pid), timeout=8)
    parked = read_state(harness, sid)
    assert parked["runtime"]["processes"] == []
    assert parked["generation"] == 1
    formal_clear(formal_db)


def test_stop_with_invalid_render_effect_lock_cleans_processes_and_skips_ledger(
        harness, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import load_config

    _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "stop-render-lock",
                     {"label.txt": "srl"})

    def prep_session():
        sid, _ = start_session(harness, repo)
        pids = [p["pid"] for p in read_state(harness, sid)["runtime"]["processes"]]
        assert pids and all(pid_alive(p) for p in pids)
        assert cli(harness, "look", sid).returncode == 0
        ledger = harness["state"] / "preview-slots.sqlite3"
        assert ledger.is_file()
        snap = (ledger.read_bytes(), stat.S_IMODE(ledger.stat().st_mode),
                ledger.stat().st_mtime_ns)
        return sid, pids, ledger, snap

    def assert_ledger_untouched(ledger, snap):
        assert ledger.read_bytes() == snap[0]
        assert stat.S_IMODE(ledger.stat().st_mode) == snap[1]
        assert ledger.stat().st_mtime_ns == snap[2]

    bad_dir = tmp_path / "render-lock-directory"
    bad_dir.mkdir()
    # 1) Directory at GODOT_RENDER_EFFECT_LOCK path: CLI stop succeeds.
    sid, pids, ledger, snap = prep_session()
    cp = cli(harness, "health", env_override={
        "GODOT_RENDER_EFFECT_LOCK": str(bad_dir)})
    assert cp.returncode != 0 and parse_single(cp)["refusal"]["code"] == "config_invalid"
    cp = cli(harness, "stop", sid, env_override={
        "GODOT_RENDER_EFFECT_LOCK": str(bad_dir)})
    stop_env = parse_single(cp)
    assert cp.returncode == 0 and stop_env["ok"] is True
    assert stop_env["status"] == "stopped"
    assert stop_env["result"]["stopped"] is True
    assert stop_env["result"]["residual_processes"] == []
    assert stop_env["result"]["ledger_cleanup_ok"] is False
    assert stop_env["result"]["ledger_refusal"]["code"] == "config_invalid"
    assert all(not pid_alive(p) for p in pids)
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "stopped" and st["runtime"]["processes"] == []
    assert_ledger_untouched(ledger, snap)

    # 2) Directory render lock with mocked stop/save count verification.
    sid2, pids2, ledger2, snap2 = prep_session()
    monkeypatch.setenv("GODOT_RENDER_EFFECT_LOCK", str(bad_dir))
    cfg_bad = load_config(allow_invalid_preview=True)
    assert cfg_bad.preview_isolation_refusal is not None
    ctx = sess.CommandContext(cfg_bad, "stop")
    stop_calls = []
    save_calls = []
    real_stop = sess.stop_runtime
    real_save = sess.save_state

    def spy_stop(*a, **kw):
        stop_calls.append(1)
        return real_stop(*a, **kw)

    def spy_save(*a, **kw):
        save_calls.append(1)
        return real_save(*a, **kw)

    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    monkeypatch.setattr(sess, "save_state", spy_save)
    try:
        env_mock = sess.cmd_stop(ctx, SimpleNamespace(session_id=sid2))
    finally:
        monkeypatch.setattr(sess, "stop_runtime", real_stop)
        monkeypatch.setattr(sess, "save_state", real_save)
        monkeypatch.delenv("GODOT_RENDER_EFFECT_LOCK", raising=False)
    assert env_mock["ok"] is True and env_mock["status"] == "stopped"
    assert len(stop_calls) == 1 and len(save_calls) == 1
    assert env_mock["result"]["ledger_cleanup_ok"] is False
    assert all(not pid_alive(p) for p in pids2)
    assert read_state(harness, sid2)["runtime"]["state"] == "stopped"
    assert_ledger_untouched(ledger2, snap2)

    # 3) Inaccessible render-effect lock path (parent directory mode 000).
    inacc_parent = tmp_path / "render-inaccessible-parent"
    inacc_parent.mkdir()
    inacc_lock = inacc_parent / "render-effect.lock"
    inacc_lock.write_bytes(b"RENDER-LOCK\n")
    inacc_lock.chmod(0o644)
    lock_data = inacc_lock.read_bytes()
    lock_mode = stat.S_IMODE(inacc_lock.stat().st_mode)
    inacc_parent.chmod(0o000)
    try:
        sid3, pids3, ledger3, snap3 = prep_session()
        cp = cli(harness, "health", env_override={
            "GODOT_RENDER_EFFECT_LOCK": str(inacc_lock)})
        assert cp.returncode != 0 and parse_single(cp)["refusal"]["code"] == "config_invalid"
        cp = cli(harness, "stop", sid3, env_override={
            "GODOT_RENDER_EFFECT_LOCK": str(inacc_lock)})
        stop_env3 = parse_single(cp)
        assert cp.returncode == 0 and stop_env3["ok"] is True
        assert stop_env3["result"]["stopped"] is True
        assert stop_env3["result"]["ledger_cleanup_ok"] is False
        assert stop_env3["result"]["ledger_refusal"]["code"] == "config_invalid"
        assert all(not pid_alive(p) for p in pids3)
        assert read_state(harness, sid3)["runtime"]["state"] == "stopped"
        assert_ledger_untouched(ledger3, snap3)

        # Inaccessible path with mocked stop/save count verification.
        sid4, pids4, ledger4, snap4 = prep_session()
        monkeypatch.setenv("GODOT_RENDER_EFFECT_LOCK", str(inacc_lock))
        cfg_bad2 = load_config(allow_invalid_preview=True)
        assert cfg_bad2.preview_isolation_refusal is not None
        ctx2 = sess.CommandContext(cfg_bad2, "stop")
        stop_calls2 = []
        save_calls2 = []

        def spy_stop2(*a, **kw):
            stop_calls2.append(1)
            return real_stop(*a, **kw)

        def spy_save2(*a, **kw):
            save_calls2.append(1)
            return real_save(*a, **kw)

        monkeypatch.setattr(sess, "stop_runtime", spy_stop2)
        monkeypatch.setattr(sess, "save_state", spy_save2)
        try:
            env_mock2 = sess.cmd_stop(ctx2, SimpleNamespace(session_id=sid4))
        finally:
            monkeypatch.setattr(sess, "stop_runtime", real_stop)
            monkeypatch.setattr(sess, "save_state", real_save)
            monkeypatch.delenv("GODOT_RENDER_EFFECT_LOCK", raising=False)
        assert env_mock2["ok"] is True and len(stop_calls2) == 1 and len(save_calls2) == 1
        assert env_mock2["result"]["ledger_cleanup_ok"] is False
        assert all(not pid_alive(p) for p in pids4)
        assert read_state(harness, sid4)["runtime"]["state"] == "stopped"
        assert_ledger_untouched(ledger4, snap4)
    finally:
        inacc_parent.chmod(0o700)
    assert inacc_lock.read_bytes() == lock_data
    assert stat.S_IMODE(inacc_lock.stat().st_mode) == lock_mode


def test_relative_configured_paths_resolve_against_parent_cwd_for_watcher(
        harness, tmp_path):
    cwd_root = tmp_path / "a" / "b" / "cwd"
    cwd_root.mkdir(parents=True)
    formal_root = cwd_root / "formal"
    formal_root.mkdir()
    formal_db = formal_root / "owners.sqlite3"
    create_formal_db(formal_db)
    formal_lock = formal_root / "deployment-admission.lock"
    formal_lock.write_bytes(b"RELATIVE-FORMAL-DEPLOY-LOCK\n")
    # From cwd_root, ../../../preview-slots.lock resolves to tmp_path.
    active_render = tmp_path / "preview-slots.lock"
    active_render.write_bytes(b"RELATIVE-ACTIVE-RENDER-LOCK\n")
    templates = cwd_root / "templates"
    templates.mkdir()
    (templates / "version.txt").write_text("4.7.2.stable")
    repo = make_repo(cwd_root / "authorized", "game", {"label.txt": "relpath"})

    parent_env = dict(harness["env"])
    for key in ("AITELIER_DEV_PREVIEW_STATE_ROOT",
                "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB",
                "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK",
                "GODOT_LIFECYCLE_DB", "GODOT_DEPLOYMENT_LOCK",
                "GODOT_RENDER_EFFECT_LOCK",
                "AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS",
                "AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR"):
        parent_env.pop(key, None)
    parent_env.update({
        "PYTHONPATH": str(REPO_ROOT),
        "AITELIER_DEV_PREVIEW_STATE_ROOT": "state",
        "GODOT_LIFECYCLE_DB": "formal/owners.sqlite3",
        "GODOT_RENDER_EFFECT_LOCK": "../../../preview-slots.lock",
        "AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS": "authorized",
        "AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR": "templates",
    })

    def run_cli(*args, cwd=cwd_root, env=parent_env):
        cp = subprocess.run(
            [sys.executable, "-m", "aitelier.dev_preview", *args],
            cwd=str(cwd), env=env, capture_output=True, text=True,
            timeout=30, stdin=subprocess.DEVNULL)
        return cp, parse_single(cp) if cp.returncode in (0, 1, 2, 130) else None

    cp, started = run_cli("start", "--project", "project-a",
                          "--attempt", "attempt-a", "--worktree", str(repo))
    assert cp.returncode == 0 and started["ok"] is True, (cp.returncode, cp.stderr)
    sid = started["identity"]["session_id"]
    state_root_abs = os.path.abspath(str(cwd_root / "state"))
    sdir = Path(state_root_abs) / "sessions" / sid
    assert (sdir / "state.json").is_file()
    st = json.loads((sdir / "state.json").read_text())
    watcher = next(p for p in st["runtime"]["processes"]
                   if p["role"] == "watcher")
    watcher_pid = watcher["pid"]
    assert pid_alive(watcher_pid)
    raw = Path(f"/proc/{watcher_pid}/environ").read_bytes()
    wenv = {}
    for part in raw.split(b"\x00"):
        if b"=" in part:
            k, v = part.split(b"=", 1)
            wenv[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    expected_owners = os.path.abspath(str(formal_db))
    expected_lock = os.path.abspath(str(formal_lock))
    expected_render = os.path.abspath(str(active_render))
    expected_state = os.path.abspath(str(cwd_root / "state"))
    expected_templates = os.path.abspath(str(templates))
    expected_roots = [os.path.realpath(str(cwd_root / "authorized"))]
    assert wenv["AITELIER_DEV_PREVIEW_STATE_ROOT"] == expected_state
    assert wenv["AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB"] == expected_owners
    assert wenv["GODOT_LIFECYCLE_DB"] == expected_owners
    assert wenv["AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK"] == expected_lock
    assert wenv["GODOT_DEPLOYMENT_LOCK"] == expected_lock
    assert wenv["GODOT_RENDER_EFFECT_LOCK"] == expected_render
    assert expected_render != str(Path(expected_state) / "preview-slots.lock")
    assert wenv["AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR"] == expected_templates
    assert wenv["AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS"].splitlines() == expected_roots
    assert os.path.isabs(wenv["HOME"]) and os.path.isabs(wenv["TMPDIR"])

    probe = (
        "import json; from aitelier.dev_preview.config import load_config; "
        "c = load_config(); "
        "print(json.dumps({"
        "'state_root': str(c.state_root), "
        "'sessions_dir': str(c.sessions_dir), "
        "'ledger_path': str(c.ledger_path), "
        "'fence_path': str(c.fence_path), "
        "'formal_owners_db': str(c.formal_owners_db), "
        "'deployment_lock': str(c.deployment_lock), "
        "'render_effect_lock': str(c.render_effect_lock), "
        "'export_templates_dir': str(c.export_templates_dir), "
        "'authorized_roots': [str(r) for r in c.authorized_roots], "
        "'godot_bin': str(c.godot_bin), "
        "'xvfb_bin': str(c.xvfb_bin)}, sort_keys=True))")

    def snapshot(cwd, env):
        cp2 = subprocess.run(
            [sys.executable, "-c", probe], cwd=str(cwd), env=env,
            capture_output=True, text=True, timeout=30)
        assert cp2.returncode == 0, (cp2.returncode, cp2.stdout, cp2.stderr)
        return json.loads(cp2.stdout.strip())

    parent_snapshot = snapshot(cwd_root, parent_env)
    assert parent_snapshot["state_root"] == expected_state
    assert parent_snapshot["formal_owners_db"] == expected_owners
    assert parent_snapshot["deployment_lock"] == expected_lock
    assert parent_snapshot["render_effect_lock"] == expected_render
    assert parent_snapshot["sessions_dir"] == os.path.abspath(
        str(Path(expected_state) / "sessions"))
    assert parent_snapshot["ledger_path"] == os.path.abspath(
        str(Path(expected_state) / "preview-slots.sqlite3"))
    assert parent_snapshot["fence_path"] == os.path.abspath(
        str(Path(expected_state) / "preview-slots.lock"))
    assert parent_snapshot["export_templates_dir"] == expected_templates
    assert parent_snapshot["authorized_roots"] == expected_roots
    # Replaying the watcher env from the watcher's session-tmp cwd observes
    # exactly the same resolved paths and formal state as the parent.
    watcher_snapshot = snapshot(sdir / "tmp", wenv)
    assert watcher_snapshot == parent_snapshot

    # Relative formal owners DB is observed by both: inserting formal demand
    # parks the session via the live watcher (no exit 1 / false demand).
    formal_insert(Path(expected_owners), "active", owner_id="formal-relative")
    wait_until(lambda: json.loads(
        (sdir / "state.json").read_text())["runtime"]["state"] == "parked",
        timeout=8)
    wait_until(lambda: not pid_alive(watcher_pid), timeout=8)
    parked = json.loads((sdir / "state.json").read_text())
    assert parked["runtime"]["processes"] == []
    assert parked["generation"] == 1
    formal_clear(Path(expected_owners))
    cp, stopped = run_cli("stop", sid)
    assert cp.returncode == 0 and stopped["ok"] is True


def test_symlink_dotdot_overrides_canonicalize_and_refuse_formal_aliases(
        harness, monkeypatch, tmp_path):
    from dataclasses import replace
    from aitelier.dev_preview import slots as slots_mod
    from aitelier.dev_preview.config import PreviewError, load_config
    from aitelier.dev_preview.slots import SlotLedger

    root = tmp_path / "symdotdot"
    deep = root / "real" / "deep"
    deep.mkdir(parents=True)
    real_target = root / "real" / "target"
    real_target.mkdir()
    lexical_target = root / "target"
    (root / "link").symlink_to(deep)
    tricky_root = root / "link" / ".." / "target"
    # Same lexical vs physical divergence as /var/run/../tmp: abspath sees
    # the decoy lexical target while kernel open/flock resolves real/target.
    assert os.path.abspath(str(tricky_root)) == str(lexical_target)
    assert os.path.realpath(str(tricky_root)) == str(real_target)

    def snap(path: Path):
        return (path.read_bytes(), stat.S_IMODE(path.stat().st_mode),
                path.stat().st_mtime_ns)

    def assert_snap(path: Path, before):
        assert snap(path) == before

    # 1) Explicit render-effect lock through symlink+.. resolving to the
    # preview fence is refused before any fence open/flock.
    state1 = real_target / "state1"
    state1.mkdir()
    fence1 = state1 / "preview-slots.lock"
    fence1.write_bytes(b"FORMAL-RENDER-DOTDOT-LOCK\n")
    fence1.chmod(0o644)
    snap1 = snap(fence1)
    alias_render = root / "link" / ".." / "target" / "state1" / "preview-slots.lock"
    assert os.path.realpath(str(alias_render)) == str(fence1)
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(state1),
        "GODOT_RENDER_EFFECT_LOCK": str(alias_render)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_snap(fence1, snap1)

    base_cfg = _inproc_cfg(monkeypatch, harness)
    bad_cfg = replace(base_cfg, state_root=state1,
                      render_effect_lock=Path(str(alias_render)))
    flock_calls = []
    real_flock = slots_mod.fcntl.flock

    def spy_flock(fd, op):
        flock_calls.append(op)
        return real_flock(fd, op)

    monkeypatch.setattr(slots_mod.fcntl, "flock", spy_flock)
    try:
        with pytest.raises(PreviewError) as ei:
            SlotLedger(bad_cfg).acquire(
                session_id="dp_" + "d" * 16, generation=1, action="look",
                timeout=1, cancel_check=lambda: False,
                formal_check=lambda: {"formal_demand": False})
    finally:
        monkeypatch.setattr(slots_mod.fcntl, "flock", real_flock)
    assert ei.value.code == "config_invalid"
    assert flock_calls == []
    assert_snap(fence1, snap1)

    # 2) State root configured through symlink+.. uses its physical fence;
    # an explicit render-effect lock at that physical fence is refused.
    state2 = real_target / "state2"
    state2.mkdir()
    fence2 = state2 / "preview-slots.lock"
    fence2.write_bytes(b"FORMAL-RENDER-DOTDOT-STATE\n")
    fence2.chmod(0o644)
    snap2 = snap(fence2)
    alias_state = root / "link" / ".." / "target" / "state2"
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(alias_state),
        "GODOT_RENDER_EFFECT_LOCK": str(fence2)})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert_snap(fence2, snap2)

    # Clean overrides through symlink+.. load canonical physical paths.
    other_lock = real_target / "other-active.lock"
    other_lock.write_bytes(b"OTHER-ACTIVE-LOCK\n")
    templates = real_target / "templates"
    templates.mkdir()
    (templates / "version.txt").write_text("4.7.2.stable")
    (templates / "web_release.zip").write_bytes(b"fake-template")
    authorized = real_target / "authorized"
    authorized.mkdir()
    for k, v in harness["env"].items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_STATE_ROOT", str(alias_state))
    monkeypatch.setenv("GODOT_RENDER_EFFECT_LOCK", str(other_lock))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR",
                       str(root / "link" / ".." / "target" / "templates"))
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS",
                       str(root / "link" / ".." / "target" / "authorized"))
    cfg = load_config()
    assert cfg.state_root == state2
    assert cfg.fence_path == fence2
    assert cfg.render_effect_lock == other_lock
    assert cfg.export_templates_dir == str(templates)
    assert cfg.authorized_roots == [authorized]

    # 3) Nonexistent formal owners DB path through symlink+.. still collides
    # canonically with the nonexistent preview ledger path.
    state3 = real_target / "state3"
    state3.mkdir()
    alias_owners = root / "link" / ".." / "target" / "state3" / "preview-slots.sqlite3"
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(state3),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": str(alias_owners),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": None,
        "GODOT_RENDER_EFFECT_LOCK": None})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"
    assert not (state3 / "preview-slots.sqlite3").exists()
    assert not (state3 / "preview-slots.lock").exists()

    # 4) Nonexistent deployment lock through symlink+.. collides with the
    # physical preview fence path.
    (real_target / "deploy-target").mkdir()
    alias_deploy = root / "link" / ".." / "target" / "deploy-target" / "preview-slots.lock"
    cp = cli(harness, "health", env_override={
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(real_target / "deploy-target"),
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": str(alias_deploy),
        "GODOT_RENDER_EFFECT_LOCK": None})
    env = parse_single(cp)
    assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid"


def test_symlink_dotdot_overrides_match_parent_and_watcher_snapshot(
        harness, tmp_path):
    root = tmp_path / "symdotdot-watch"
    real = root / "real"
    deep = real / "deep"
    deep.mkdir(parents=True)
    (root / "link").symlink_to(deep)
    tricky = lambda *parts: root / "link" / ".." / Path(*parts)
    formal_dir = real / "formal"
    formal_dir.mkdir()
    formal_db = formal_dir / "owners.sqlite3"
    create_formal_db(formal_db)
    formal_lock = formal_dir / "deployment-admission.lock"
    formal_lock.write_bytes(b"SYMDOTDOT-FORMAL-DEPLOY-LOCK\n")
    active_render = real / "active-render.lock"
    active_render.write_bytes(b"SYMDOTDOT-ACTIVE-RENDER-LOCK\n")
    templates = real / "templates"
    templates.mkdir()
    (templates / "version.txt").write_text("4.7.2.stable")
    (templates / "web_release.zip").write_bytes(b"fake-template")
    repo = make_repo(real / "authorized", "game", {"label.txt": "symwatch"})

    parent_env = dict(harness["env"])
    for key in ("AITELIER_DEV_PREVIEW_STATE_ROOT",
                "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB",
                "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK",
                "GODOT_LIFECYCLE_DB", "GODOT_DEPLOYMENT_LOCK",
                "GODOT_RENDER_EFFECT_LOCK",
                "AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS",
                "AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR"):
        parent_env.pop(key, None)
    parent_env.update({
        "PYTHONPATH": str(REPO_ROOT),
        "AITELIER_DEV_PREVIEW_STATE_ROOT": str(tricky("state")),
        "GODOT_LIFECYCLE_DB": str(tricky("formal", "owners.sqlite3")),
        "GODOT_DEPLOYMENT_LOCK": str(tricky("formal", "deployment-admission.lock")),
        "GODOT_RENDER_EFFECT_LOCK": str(tricky("active-render.lock")),
        "AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS": str(tricky("authorized")),
        "AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR": str(tricky("templates")),
    })
    cp = subprocess.run(
        [sys.executable, "-m", "aitelier.dev_preview", "start",
         "--project", "project-a", "--attempt", "attempt-a",
         "--worktree", str(repo)],
        cwd=str(root), env=parent_env, capture_output=True, text=True,
        timeout=30, stdin=subprocess.DEVNULL)
    started = parse_single(cp)
    assert cp.returncode == 0 and started["ok"] is True, (cp.returncode, cp.stderr)
    sid = started["identity"]["session_id"]
    expected_state = os.path.realpath(str(tricky("state")))
    expected_sessions = os.path.realpath(str(tricky("state", "sessions")))
    sdir = Path(expected_state) / "sessions" / sid
    assert (sdir / "state.json").is_file()
    st = json.loads((sdir / "state.json").read_text())
    watcher = next(p for p in st["runtime"]["processes"]
                   if p["role"] == "watcher")
    watcher_pid = watcher["pid"]
    assert pid_alive(watcher_pid)
    raw = Path(f"/proc/{watcher_pid}/environ").read_bytes()
    wenv = {}
    for part in raw.split(b"\x00"):
        if b"=" in part:
            k, v = part.split(b"=", 1)
            wenv[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    expected_owners = os.path.realpath(str(formal_db))
    expected_lock = os.path.realpath(str(formal_lock))
    expected_render = os.path.realpath(str(active_render))
    expected_templates = os.path.realpath(str(templates))
    expected_roots = [os.path.realpath(str(real / "authorized"))]
    assert wenv["AITELIER_DEV_PREVIEW_STATE_ROOT"] == expected_state
    assert wenv["AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB"] == expected_owners
    assert wenv["GODOT_LIFECYCLE_DB"] == expected_owners
    assert wenv["AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK"] == expected_lock
    assert wenv["GODOT_DEPLOYMENT_LOCK"] == expected_lock
    assert wenv["GODOT_RENDER_EFFECT_LOCK"] == expected_render
    assert wenv["AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR"] == expected_templates
    assert wenv["AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS"].splitlines() == expected_roots
    assert wenv["AITELIER_DEV_PREVIEW_START_WAIT_SEC"] == "5.0"
    # Forwarded values are physical canonical, not lexical abspath decoys.
    assert expected_state != os.path.abspath(str(tricky("state")))
    assert wenv["AITELIER_DEV_PREVIEW_STATE_ROOT"] != os.path.abspath(
        str(tricky("state")))
    assert wenv["GODOT_RENDER_EFFECT_LOCK"] != os.path.abspath(
        str(tricky("active-render.lock")))

    probe = (
        "import json; from aitelier.dev_preview.config import load_config; "
        "c = load_config(); print(json.dumps({"
        "'state_root': str(c.state_root), 'sessions_dir': str(c.sessions_dir), "
        "'ledger_path': str(c.ledger_path), 'fence_path': str(c.fence_path), "
        "'formal_owners_db': str(c.formal_owners_db), "
        "'deployment_lock': str(c.deployment_lock), "
        "'render_effect_lock': str(c.render_effect_lock), "
        "'export_templates_dir': str(c.export_templates_dir), "
        "'authorized_roots': [str(r) for r in c.authorized_roots]}, sort_keys=True))")

    def snapshot(cwd, env):
        cp2 = subprocess.run(
            [sys.executable, "-c", probe], cwd=str(cwd), env=env,
            capture_output=True, text=True, timeout=30)
        assert cp2.returncode == 0, (cp2.returncode, cp2.stdout, cp2.stderr)
        return json.loads(cp2.stdout.strip())

    parent_snapshot = snapshot(root, parent_env)
    watcher_snapshot = snapshot(sdir / "tmp", wenv)
    assert watcher_snapshot == parent_snapshot
    assert parent_snapshot["state_root"] == expected_state
    assert parent_snapshot["sessions_dir"] == expected_sessions
    assert parent_snapshot["fence_path"] == os.path.join(
        expected_state, "preview-slots.lock")
    assert parent_snapshot["formal_owners_db"] == expected_owners
    assert parent_snapshot["deployment_lock"] == expected_lock
    assert parent_snapshot["render_effect_lock"] == expected_render
    assert parent_snapshot["export_templates_dir"] == expected_templates
    assert parent_snapshot["authorized_roots"] == expected_roots

    formal_insert(Path(expected_owners), "active", owner_id="formal-symdotdot")
    wait_until(lambda: json.loads(
        (sdir / "state.json").read_text())["runtime"]["state"] == "parked",
        timeout=8)
    wait_until(lambda: not pid_alive(watcher_pid), timeout=8)
    formal_clear(Path(expected_owners))
    cp = subprocess.run(
        [sys.executable, "-m", "aitelier.dev_preview", "stop", sid],
        cwd=str(root), env=parent_env, capture_output=True, text=True,
        timeout=30, stdin=subprocess.DEVNULL)
    stopped = parse_single(cp)
    assert cp.returncode == 0 and stopped["ok"] is True


def test_watcher_env_forwards_start_wait_and_short_registration_deadline(
        harness, monkeypatch, tmp_path):
    from aitelier.dev_preview import runtime as rt

    from dataclasses import replace
    import math
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness,
                      AITELIER_DEV_PREVIEW_START_WAIT_SEC="0.25")
    sdir = tmp_path / "short-watch-registration"
    sdir.mkdir()
    (sdir / "tmp").mkdir()
    (sdir / "home").mkdir()
    captured = {}
    real_popen = rt.subprocess.Popen

    def spy_popen(cmd, *args, **kwargs):
        captured["env"] = dict(kwargs.get("env") or {})
        captured["cwd"] = kwargs.get("cwd")
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(rt.subprocess, "Popen", spy_popen)
    sid = "dp_" + "a" * 16
    t0 = time.monotonic()
    rec = rt.start_watcher(cfg, sdir, sid)
    reg_fd = rec.pop("_registration_fd", None)
    try:
        assert captured["env"]["AITELIER_DEV_PREVIEW_START_WAIT_SEC"] == "0.25"
        forwarded_deadline = float(
            captured["env"]["AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE"])
        assert math.isfinite(forwarded_deadline)
        assert forwarded_deadline >= t0 and forwarded_deadline <= t0 + 1.0
        assert captured["env"]["AITELIER_DEV_PREVIEW_REGISTRATION_FD"].isdigit()
        assert captured["cwd"] == str(sdir / "tmp")
        deadline = time.monotonic() + 5.0
        while pid_alive(rec["pid"]) and time.monotonic() < deadline:
            time.sleep(0.01)
        elapsed = time.monotonic() - t0
        assert not pid_alive(rec["pid"])
        # Must honor the parent's 0.25s setting, not the child default 15s/10s.
        assert elapsed < 5.0, elapsed
    finally:
        if pid_alive(rec["pid"]):
            try:
                os.kill(rec["pid"], signal.SIGKILL)
            except OSError:
                pass
        if reg_fd is not None:
            os.close(reg_fd)
    nonfinite = replace(cfg, start_wait_sec=float("nan"))
    with pytest.raises(PreviewError):
        rt.start_watcher(nonfinite, sdir, sid)


def test_watcher_registration_deadline_rejects_delayed_wakeup_and_slow_load(
        harness, monkeypatch, capsys):
    from aitelier.dev_preview import session as sess

    _inproc_cfg(monkeypatch, harness,
                AITELIER_DEV_PREVIEW_WATCH_TOKEN="w" * 32)
    sid = "dp_" + "b" * 16

    class Clock:
        def __init__(self, start=100.0):
            self.t = start
            self.jump_to = None

        def monotonic(self):
            return self.t

        def sleep(self, _dt):
            self.t += _dt
            if self.jump_to is not None and self.t < self.jump_to:
                self.t = self.jump_to

    # Simulated registration failure honors both short and 5s parent bounds.
    for raw_wait in ("0.25", "5"):
        monkeypatch.setenv("AITELIER_DEV_PREVIEW_START_WAIT_SEC", raw_wait)
        clock = Clock(200.0)
        monkeypatch.setenv("AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE",
                           str(200.0 + float(raw_wait)))
        monkeypatch.setattr(sess.time, "monotonic", clock.monotonic)
        monkeypatch.setattr(sess.time, "sleep", clock.sleep)
        monkeypatch.setattr(sess, "_watch_load_registered",
                            lambda *a, **kw: None)
        rc = sess.watch_main([sid])
        out = capsys.readouterr().out
        assert rc != 0
        refusal = json.loads(out.strip().splitlines()[-1])["refusal"]
        assert refusal["code"] == "not_authorized"
        elapsed = clock.t - 200.0
        assert float(raw_wait) - 0.001 <= elapsed <= float(raw_wait) + 0.03
        assert elapsed < 9.0

    # A sleep that wakes past the deadline cannot accept registration.
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_START_WAIT_SEC", "5")
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE", "305.0")
    clock = Clock(300.0)
    clock.jump_to = 311.0
    monkeypatch.setattr(sess.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sess.time, "sleep", clock.sleep)
    calls = []
    state = {"n": 0}

    def load_after_wakeup(*a, **kw):
        calls.append(clock.t)
        state["n"] += 1
        if state["n"] == 1:
            return None
        return {"registered": True}

    monkeypatch.setattr(sess, "_watch_load_registered", load_after_wakeup)
    rc = sess.watch_main([sid])
    out = capsys.readouterr().out
    assert rc != 0
    assert json.loads(out.strip().splitlines()[-1])["refusal"]["code"] == \
        "not_authorized"
    assert len(calls) == 1  # never loaded/accepted after the delayed wakeup

    # A slow registration read that completes past the deadline is rejected.
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE", "405.0")
    clock = Clock(400.0)
    monkeypatch.setattr(sess.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sess.time, "sleep", clock.sleep)

    def slow_load(*a, **kw):
        clock.t = 411.0
        return {"registered": True}

    monkeypatch.setattr(sess, "_watch_load_registered", slow_load)
    rc = sess.watch_main([sid])
    out = capsys.readouterr().out
    assert rc != 0
    assert json.loads(out.strip().splitlines()[-1])["refusal"]["code"] == \
        "not_authorized"

    # Missing/invalid/non-finite deadlines fail closed even when a late
    # registration would otherwise be visible at child startup 100.26.
    for raw_deadline in (None, "", "not-a-number", "nan", "inf", "-inf", "100.25"):
        clock = Clock(100.26)
        monkeypatch.setattr(sess.time, "monotonic", clock.monotonic)
        monkeypatch.setattr(sess.time, "sleep", clock.sleep)
        if raw_deadline is None:
            monkeypatch.delenv(
                "AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE", raising=False)
        else:
            monkeypatch.setenv(
                "AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE", raw_deadline)
        formal_calls = []
        loaded = []
        monkeypatch.setattr(
            sess, "_watch_load_registered",
            lambda *a, **kw: loaded.append(1) or {"session_id": sid})
        monkeypatch.setattr(
            sess, "check_formal_demand",
            lambda *a, **kw: formal_calls.append(1) or {"formal_demand": False})
        rc = sess.watch_main([sid])
        out = capsys.readouterr().out
        assert rc != 0, raw_deadline
        assert json.loads(out.strip().splitlines()[-1])["refusal"]["code"] == \
            "not_authorized"
        assert formal_calls == [] and loaded == [], raw_deadline


def test_owners_db_symlink_preserves_lexical_lock_discovery_and_watcher(
        harness, monkeypatch, tmp_path):
    from aitelier.dev_preview.config import load_config
    from aitelier.dev_preview.slots import check_formal_demand

    root = tmp_path / "owners-symlink-formal"
    formal = root / "formal"
    store = root / "store"
    formal.mkdir(parents=True)
    store.mkdir()
    store_db = store / "owners.sqlite3"
    create_formal_db(store_db)
    owners_link = formal / "owners.sqlite3"
    owners_link.symlink_to(store_db)
    dep_lock = formal / "deployment-admission.lock"
    dep_lock.write_bytes(b"")
    render_lock = formal / "render-effect.lock"
    render_lock.write_bytes(b"")

    for k, v in harness["env"].items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.delenv("AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB", raising=False)
    monkeypatch.setenv("GODOT_LIFECYCLE_DB", str(owners_link))
    monkeypatch.delenv("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK", raising=False)
    monkeypatch.delenv("GODOT_DEPLOYMENT_LOCK", raising=False)
    monkeypatch.delenv("GODOT_RENDER_EFFECT_LOCK", raising=False)
    cfg = load_config()
    assert cfg.formal_owners_db == owners_link
    assert cfg.deployment_lock == dep_lock
    assert cfg.render_effect_lock == render_lock
    assert check_formal_demand(cfg)["formal_demand"] is False

    override = {
        "GODOT_LIFECYCLE_DB": str(owners_link),
        "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": None,
        "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": None,
        "GODOT_DEPLOYMENT_LOCK": None,
        "GODOT_RENDER_EFFECT_LOCK": None,
    }
    repo = make_repo(harness["authorized"], "owners-symlink-watch",
                     {"label.txt": "osym"})
    sid, _ = start_session(harness, repo, **override)
    sd = session_dir(harness, sid)
    st = read_state(harness, sid)
    watcher = next(p for p in st["runtime"]["processes"]
                   if p["role"] == "watcher")
    watcher_pid = watcher["pid"]
    raw = Path(f"/proc/{watcher_pid}/environ").read_bytes()
    wenv = {}
    for part in raw.split(b"\x00"):
        if b"=" in part:
            k, v = part.split(b"=", 1)
            wenv[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    # Lexical endpoint is forwarded so default sibling lock discovery matches
    # the formal harness, not the symlink target /store directory.
    assert wenv["AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB"] == str(owners_link)
    assert wenv["GODOT_LIFECYCLE_DB"] == str(owners_link)
    assert wenv["AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK"] == str(dep_lock)
    assert wenv["GODOT_DEPLOYMENT_LOCK"] == str(dep_lock)
    assert wenv["GODOT_RENDER_EFFECT_LOCK"] == str(render_lock)

    # Holding the actual lexical formal deployment lock produces demand.
    fd = os.open(str(dep_lock), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        demand = check_formal_demand(cfg)
        assert demand["formal_demand"] is True
        assert demand["deployment_fence_held"] is True
        assert demand["owners_ledger_readable"] is True
        wait_until(lambda: read_state(harness, sid)["runtime"]["state"] ==
                   "parked", timeout=8)
        wait_until(lambda: not pid_alive(watcher_pid), timeout=8)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    parked = read_state(harness, sid)
    assert parked["runtime"]["processes"] == []
    formal_clear(store_db)


def test_trailing_dot_components_do_not_bypass_endpoint_symlink_refusal(
        harness, monkeypatch, tmp_path):
    from aitelier.dev_preview import runtime as rt

    # State root symlink with trailing '/.' variants is refused identically.
    real_state = tmp_path / "dot-real-state"
    real_state.mkdir()
    link_state = tmp_path / "dot-link-state"
    link_state.symlink_to(real_state)
    for raw in (str(link_state), str(link_state) + "/.",
                str(link_state) + "/./", str(link_state) + "/./.",
                str(link_state) + "/././"):
        cp = cli(harness, "health", env_override={
            "AITELIER_DEV_PREVIEW_STATE_ROOT": raw})
        env = parse_single(cp)
        assert cp.returncode != 0 and env["refusal"]["code"] == "config_invalid", raw

    # Export templates symlink with trailing '/.' is still refused, never copied.
    shared = tmp_path / "dot-templates-real"
    shared.mkdir()
    (shared / "version.txt").write_text("4.7.2.stable")
    (shared / "web_release.zip").write_bytes(b"dot-template")
    shared_before = tree_snapshot(shared)
    link_tpl = tmp_path / "dot-templates-link"
    link_tpl.symlink_to(shared)
    for idx, suffix in enumerate(("/.", "/./", "/./.")):
        cfg = _inproc_cfg(
            monkeypatch, harness,
            AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR=str(link_tpl) + suffix)
        assert cfg.export_templates_dir == str(link_tpl)
        home = tmp_path / f"dot-tpl-home-{idx}"
        assert rt.prepare_web_templates(cfg, home) is None
        assert not home.exists()
        assert tree_snapshot(shared) == shared_before


def test_start_cleans_up_when_watcher_registration_is_late(
        harness, monkeypatch):
    from types import SimpleNamespace
    import secrets
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness,
                      AITELIER_DEV_PREVIEW_START_WAIT_SEC="0.3")
    repo = make_repo(harness["authorized"], "late-watch-registration",
                     {"label.txt": "lw"})
    spawned = []
    reg_rfd, reg_wfd = os.pipe()

    def late_start(cfg_, sdir_, sid_):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(2)",
             sys.executable, "aitelier.dev_preview", "_watch", sid_],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, process_group=0)
        rec = rt._record_process("watcher", proc, proc.pid)
        rec["watcher_token"] = secrets.token_hex(16)
        rec["_registration_fd"] = reg_rfd
        spawned.append(proc.pid)
        return rec

    stop_calls = []
    real_stop = sess.stop_runtime

    def spy_stop(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append((reason_, [p.get("pid") for p in
                                     runtime_.get("processes", [])]))
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(sess, "start_watcher", late_start)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    try:
        with pytest.raises(PreviewError) as ei:
            sess.cmd_start(ctx, args)
    finally:
        os.close(reg_wfd)
    assert ei.value.code == "runtime_start_failed"
    assert stop_calls and stop_calls[0][0] == "runtime_start_failed"
    assert spawned and not pid_alive(spawned[0])
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")


def test_registration_ack_from_saved_state_cannot_satisfy_pipe(
        harness, monkeypatch):
    from types import SimpleNamespace
    import secrets
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness,
                      AITELIER_DEV_PREVIEW_START_WAIT_SEC="0.3")
    repo = make_repo(harness["authorized"], "forge-registration-ack",
                     {"label.txt": "forge"})
    reg_rfd, reg_wfd = os.pipe()
    spawned = []

    def fake_start(cfg_, sdir_, sid_):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(2)",
             sys.executable, "aitelier.dev_preview", "_watch", sid_],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, process_group=0)
        rec = rt._record_process("watcher", proc, proc.pid)
        rec["watcher_token"] = secrets.token_hex(16)
        rec["_registration_fd"] = reg_rfd
        spawned.append(proc.pid)
        return rec

    forged = []
    real_save = sess.save_state

    def forge_ack_file(sdir_, session_):
        real_save(sdir_, session_)
        rt_ = session_.get("runtime") or {}
        watcher = next((p for p in (rt_.get("processes") or [])
                        if isinstance(p, dict) and p.get("role") == "watcher"),
                       None)
        if rt_.get("state") == "running" and watcher and not forged:
            # Simulate another writer deriving the old file ack solely from
            # persisted state (session id, watcher pid/token).
            path = Path(sdir_) / "tmp" / "watcher-registration.json"
            path.write_text(json.dumps({
                "registered": True,
                "session_id": session_["session_id"],
                "pid": watcher.get("pid"),
                "token": watcher.get("watcher_token"),
            }))
            forged.append(path)

    stop_calls = []
    real_stop = sess.stop_runtime

    def spy_stop(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append(reason_)
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(sess, "start_watcher", fake_start)
    monkeypatch.setattr(sess, "save_state", forge_ack_file)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    try:
        with pytest.raises(PreviewError) as ei:
            sess.cmd_start(ctx, args)
    finally:
        os.close(reg_wfd)
    assert ei.value.code == "runtime_start_failed"
    assert forged and forged[0].is_file()
    assert spawned and not pid_alive(spawned[0])
    assert stop_calls and stop_calls[0] == "runtime_start_failed"
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")


def test_registration_deadline_upper_bounds_and_delayed_liveness_checks(
        harness, monkeypatch, capsys, tmp_path):
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    _inproc_cfg(monkeypatch, harness,
                AITELIER_DEV_PREVIEW_WATCH_TOKEN="w" * 32,
                AITELIER_DEV_PREVIEW_START_WAIT_SEC="0.25")
    sid = "dp_" + "e" * 16

    class Clock:
        def __init__(self, start=100.0):
            self.t = start

        def monotonic(self):
            return self.t

        def sleep(self, dt):
            self.t += dt

    # Child start 100.0 + configured 0.25 caps a future forwarded deadline.
    clock = Clock(100.0)
    monkeypatch.setattr(sess.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sess.time, "sleep", clock.sleep)
    monkeypatch.setenv("AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE", "105.0")
    formal_calls = []

    def late_registration(*a, **kw):
        clock.t = 100.5
        return {"session_id": sid}

    monkeypatch.setattr(sess, "_watch_load_registered", late_registration)
    monkeypatch.setattr(
        sess, "check_formal_demand",
        lambda *a, **kw: formal_calls.append(1) or {"formal_demand": False})
    rc = sess.watch_main([sid])
    out = capsys.readouterr().out
    assert rc != 0
    assert json.loads(out.strip().splitlines()[-1])["refusal"]["code"] == \
        "not_authorized"
    assert formal_calls == []

    cfg = _inproc_cfg(monkeypatch, harness,
                      AITELIER_DEV_PREVIEW_START_WAIT_SEC="0.25")

    def ack_pipe(sid_, pid_, token_):
        rfd, wfd = os.pipe()
        os.write(wfd, json.dumps({
            "registered": True, "session_id": sid_, "pid": pid_,
            "token": token_}).encode())
        os.close(wfd)
        return rfd

    # Matching ack followed by a delayed watcher_alive past the deadline fails.
    token = "t" * 32
    watcher = {"role": "watcher", "pid": 43210, "pgid": 43210,
               "watcher_token": token}
    runtime = {"state": "running", "mode": "headless", "generation": 1,
               "display": None, "processes": [watcher]}
    clock = Clock(100.0)
    monkeypatch.setattr(sess.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sess.time, "sleep", clock.sleep)
    rfd = ack_pipe(sid, 43210, token)
    try:
        def delayed_watcher_alive(*a, **kw):
            clock.t = 100.4
            return True

        monkeypatch.setattr(sess, "watcher_alive", delayed_watcher_alive)
        monkeypatch.setattr(sess, "runtime_alive", lambda *a, **kw: True)
        with pytest.raises(PreviewError) as ei:
            sess._confirm_watcher_registered(cfg, runtime, tmp_path, sid,
                                             105.0, rfd)
        assert ei.value.code == "runtime_start_failed"
    finally:
        os.close(rfd)

    # A delayed runtime_alive check past the deadline also fails.
    clock = Clock(100.0)
    monkeypatch.setattr(sess.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sess.time, "sleep", clock.sleep)
    rfd = ack_pipe(sid, 43210, token)
    try:
        def delayed_runtime_alive(*a, **kw):
            clock.t = 100.4
            return True

        monkeypatch.setattr(sess, "watcher_alive", lambda *a, **kw: True)
        monkeypatch.setattr(sess, "runtime_alive", delayed_runtime_alive)
        with pytest.raises(PreviewError) as ei2:
            sess._confirm_watcher_registered(cfg, runtime, tmp_path, sid,
                                             105.0, rfd)
        assert ei2.value.code == "runtime_start_failed"
    finally:
        os.close(rfd)


def test_start_refuses_when_runtime_dies_before_watcher_confirmation(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "runtime-dies-confirm",
                     {"label.txt": "rdc"})
    real_save = sess.save_state
    killed = {"v": False}

    def kill_godot_after_running_save(sdir_, session_):
        real_save(sdir_, session_)
        rt_ = session_.get("runtime") or {}
        if not killed["v"] and rt_.get("state") == "running":
            godot = next((p for p in (rt_.get("processes") or [])
                          if isinstance(p, dict) and
                          p.get("role") == "godot"), None)
            if godot is not None:
                killed["v"] = True
                try:
                    os.kill(godot["pid"], signal.SIGKILL)
                except OSError:
                    pass

    stop_calls = []
    real_stop = sess.stop_runtime

    def spy_stop(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append(reason_)
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(sess, "save_state", kill_godot_after_running_save)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_start(ctx, args)
    assert ei.value.code == "runtime_start_failed"
    assert killed["v"] is True
    assert stop_calls and stop_calls[0] == "runtime_start_failed"
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")


def test_keyboardinterrupt_during_ack_cleans_up_start_and_restore(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess

    cfg = _inproc_cfg(monkeypatch, harness)

    def interrupt_confirm(*a, **kw):
        raise KeyboardInterrupt()

    stop_calls = []
    real_stop = sess.stop_runtime

    def spy_stop(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append(reason_)
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(sess, "_confirm_watcher_registered", interrupt_confirm)
    monkeypatch.setattr(sess, "stop_runtime", spy_stop)
    repo = make_repo(harness["authorized"], "interrupt-ack",
                     {"label.txt": "ia"})
    before = len(record_lines(harness))
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(KeyboardInterrupt):
        sess.cmd_start(ctx, args)
    assert stop_calls and stop_calls[0] == "runtime_start_failed"
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")
    new_records = record_lines(harness)[before:]
    assert all(not pid_alive(r["pid"]) for r in new_records
               if r.get("kind") == "resident")

    # Parked restoration acknowledgement interrupt also cleans up/terminates.
    repo2 = make_repo(harness["authorized"], "interrupt-ack-restore",
                      {"label.txt": "iar"})
    sid2, _ = start_session(harness, repo2)
    formal_insert(harness["owners_db"], "active")
    wait_until(lambda: read_state(harness, sid2)["runtime"]["state"] ==
               "parked", timeout=8)
    formal_clear(harness["owners_db"])
    stop_calls.clear()
    before2 = len(record_lines(harness))
    ctx2 = sess.CommandContext(cfg, "look")
    with pytest.raises(KeyboardInterrupt):
        sess.cmd_look(ctx2, SimpleNamespace(session_id=sid2, timeout=None))
    assert stop_calls and stop_calls[0] == "runtime_start_failed"
    st2 = read_state(harness, sid2)
    assert st2["runtime"]["state"] == "failed"
    assert st2["runtime"].get("processes") == []
    assert not st2["runtime"].get("residual_unconfirmed")
    new_records2 = record_lines(harness)[before2:]
    assert all(not pid_alive(r["pid"]) for r in new_records2
               if r.get("kind") == "resident")


def test_reload_registration_timeout_propagates_unconfirmed_residuals(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "reload-residual-confirm",
                     {"label.txt": "old"})
    sid, _ = start_session(harness, repo)
    (repo / "label.txt").write_text("new")
    real_stop = sess.stop_runtime

    def fake_stop(cfg_, runtime_, reason_="stopped", **kw):
        res = real_stop(cfg_, runtime_, reason_, **kw)
        if reason_ == "runtime_start_failed":
            rec = {"role": "watcher", "pid": 999994, "pgid": 999994,
                   "boot_id": boot_id(), "process_start_ticks": "1",
                   "status": "unknown",
                   "reason": "injected unconfirmed candidate cleanup"}
            return {"stopped": False, "residual_processes": [rec],
                    "residual_records": [rec], "residual_groups": [],
                    "killed": False}
        return res

    def fail_confirm(*a, **kw):
        raise PreviewError("runtime_start_failed",
                           "injected registration timeout",
                           status="failed", blocked_by="runtime_absent")

    monkeypatch.setattr(sess, "_confirm_watcher_registered", fail_confirm)
    monkeypatch.setattr(sess, "stop_runtime", fake_stop)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid, reuse_cache=False))
    err = ei.value
    assert err.code == "runtime_start_failed"
    assert err.needs_reconciliation is True
    assert err.extra.get("residual_records")
    assert any(r.get("pid") == 999994
               for r in err.extra.get("residual_records") or [])
    st = read_state(harness, sid)
    assert st["runtime"].get("residual_unconfirmed") is True
    assert any(r.get("pid") == 999994
               for r in st["runtime"].get("residual_records") or [])


def test_root_dot_normalization_refused_for_state_and_templates(
        harness, monkeypatch, tmp_path):
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.envelope import write_private_dir

    cfg = _inproc_cfg(monkeypatch, harness,
                      AITELIER_DEV_PREVIEW_STATE_ROOT="/.")
    assert cfg.state_root == Path("/")
    assert cfg.fence_path == Path("/preview-slots.lock")
    assert cfg.ledger_path == Path("/preview-slots.sqlite3")
    with pytest.raises(OSError) as wroot:
        write_private_dir(cfg.state_root)
    assert "filesystem root" in str(wroot.value)

    # CLI start must refuse and must not redirect state into the cwd.
    workdir = tmp_path / "rootdot-cwd"
    workdir.mkdir()
    repo = make_repo(harness["authorized"], "rootdot-state",
                     {"label.txt": "rds"})
    run_env = {**harness["env"], "AITELIER_DEV_PREVIEW_STATE_ROOT": "/."}
    cp = subprocess.run(
        [sys.executable, "-m", "aitelier.dev_preview", "start",
         "--project", "project-a", "--attempt", "attempt-a",
         "--worktree", str(repo)],
        cwd=str(workdir), env=run_env, capture_output=True, text=True,
        timeout=30, stdin=subprocess.DEVNULL)
    env = parse_single(cp)
    assert cp.returncode != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "session_layout_invalid"
    assert list(workdir.iterdir()) == []

    # Export templates with root-dot variants resolve to "/" and are refused
    # without attempting a recursive copy.
    for idx, raw in enumerate(("/.", "/./", "/./.", "//.")):
        cfg_t = _inproc_cfg(
            monkeypatch, harness,
            AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR=raw)
        assert cfg_t.export_templates_dir == "/"
        home = tmp_path / f"rootdot-tpl-home-{idx}"
        home.mkdir()
        assert rt.prepare_web_templates(cfg_t, home) is None
        assert list(home.iterdir()) == []


def test_post_launch_verification_interrupt_and_popen_cleanup(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "post-launch-interrupt",
                     {"label.txt": "pli"})
    watcher_fds = []
    real_sw = sess.start_watcher

    def sw_spy(cfg_, sdir_, sid_):
        rec = real_sw(cfg_, sdir_, sid_)
        watcher_fds.append(rec.get("_registration_fd"))
        return rec

    real_watcher_alive = sess.watcher_alive
    interrupted = {"v": False}

    def watcher_alive_ki(*a, **kw):
        if not interrupted["v"]:
            interrupted["v"] = True
            raise KeyboardInterrupt()
        return real_watcher_alive(*a, **kw)

    stop_calls = []
    real_stop = sess.stop_runtime

    def stop_spy(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append(reason_)
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(sess, "start_watcher", sw_spy)
    monkeypatch.setattr(sess, "watcher_alive", watcher_alive_ki)
    monkeypatch.setattr(sess, "stop_runtime", stop_spy)
    before = len(record_lines(harness))
    fds_before = set(os.listdir("/proc/self/fd"))
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(KeyboardInterrupt) as ki:
        sess.cmd_start(ctx, args)
    assert interrupted["v"] is True
    assert stop_calls and stop_calls[0] == "runtime_start_failed"
    assert watcher_fds and watcher_fds[0] is not None
    with pytest.raises(OSError):
        os.fstat(watcher_fds[0])
    assert not (set(os.listdir("/proc/self/fd")) - fds_before)
    assert getattr(ki.value, "extra", {}).get("cleanup_confirmed") is True
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")
    new_records = record_lines(harness)[before:]
    assert new_records
    assert all(not pid_alive(r["pid"]) for r in new_records
               if r.get("kind") == "resident")

    # Popen interruption before/around spawn closes both pipe ends and stops
    # any child that was actually started.
    sdir = harness["root"] / "popen-interrupt-sdir"
    for sub in (sdir, sdir / "tmp", sdir / "home"):
        sub.mkdir(parents=True, exist_ok=True)
    sid2 = "dp_" + "b" * 16
    real_popen = rt.subprocess.Popen

    with monkeypatch.context() as m:
        def ki_popen(cmd, *a, **kw):
            raise KeyboardInterrupt()

        m.setattr(rt.subprocess, "Popen", ki_popen)
        fds_before = set(os.listdir("/proc/self/fd"))
        with pytest.raises(KeyboardInterrupt):
            rt.start_watcher(cfg, sdir, sid2)
        assert not (set(os.listdir("/proc/self/fd")) - fds_before)

    with monkeypatch.context() as m:
        spawned = []

        def spawn_then_ki(cmd, *a, **kw):
            proc = real_popen(cmd, *a, **kw)
            spawned.append(proc)
            raise KeyboardInterrupt()

        m.setattr(rt.subprocess, "Popen", spawn_then_ki)
        fds_before = set(os.listdir("/proc/self/fd"))
        with pytest.raises(KeyboardInterrupt):
            rt.start_watcher(cfg, sdir, sid2)
        assert spawned and not pid_alive(spawned[0].pid)
        assert not (set(os.listdir("/proc/self/fd")) - fds_before)

    with monkeypatch.context() as m:
        spawned2 = []

        def spawn_then_record_ki(cmd, *a, **kw):
            proc = real_popen(cmd, *a, **kw)
            spawned2.append(proc)
            return proc

        def record_ki(*a, **kw):
            raise KeyboardInterrupt()

        m.setattr(rt.subprocess, "Popen", spawn_then_record_ki)
        m.setattr(rt, "_record_process", record_ki)
        fds_before = set(os.listdir("/proc/self/fd"))
        with pytest.raises(KeyboardInterrupt):
            rt.start_watcher(cfg, sdir, sid2)
        assert spawned2 and not pid_alive(spawned2[0].pid)
        assert not (set(os.listdir("/proc/self/fd")) - fds_before)


def test_reload_rollback_survives_candidate_shutdown_interruption(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    for idx, kind in enumerate(("KeyboardInterrupt", "OSError")):
        repo = make_repo(harness["authorized"], f"reload-stop-int-{idx}",
                         {"label.txt": "old"})
        sid, _ = start_session(harness, repo)
        sd = session_dir(harness, sid)
        manifest0 = (sd / "manifest.json").read_bytes()
        old_pid = read_state(harness, sid)["runtime"]["pid"]
        (repo / "label.txt").write_text("new")
        captured = {"runtime": None}
        armed = {"v": False}
        real_launch = sess._launch_runtime
        real_stop = sess.stop_runtime

        def spy_launch(*a, **kw):
            res = real_launch(*a, **kw)
            captured["runtime"] = res
            armed["v"] = True
            return res

        def fail_confirm(*a, **kw):
            raise PreviewError("runtime_start_failed",
                               "injected registration timeout",
                               status="failed", blocked_by="runtime_absent")

        def interrupting_stop(cfg_, runtime_, reason_="stopped", **kw):
            if armed["v"] and reason_ == "runtime_start_failed":
                if kind == "KeyboardInterrupt":
                    raise KeyboardInterrupt()
                raise OSError("injected candidate shutdown failure")
            return real_stop(cfg_, runtime_, reason_, **kw)

        with monkeypatch.context() as m:
            m.setattr(sess, "_launch_runtime", spy_launch)
            m.setattr(sess, "_confirm_watcher_registered", fail_confirm)
            m.setattr(sess, "stop_runtime", interrupting_stop)
            ctx = sess.CommandContext(cfg, "reload")
            with pytest.raises(PreviewError) as ei:
                sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                                     reuse_cache=False))
        new_rt = captured["runtime"]
        assert new_rt is not None
        try:
            err = ei.value
            assert err.code == "runtime_start_failed"
            assert err.needs_reconciliation is True
            assert err.extra.get("previous_generation_preserved") is False
            assert any("candidate shutdown interrupted" in str(e)
                       for e in err.extra.get("rollback_errors") or [])
            assert err.extra.get("residual_records")
            assert err.extra.get("residual_processes")
            assert err.extra.get("cleanup_confirmed") is False
            assert err.extra.get("residuals_persisted") is True
            st = read_state(harness, sid)
            assert st["generation"] == 1
            assert (sd / "source" / "label.txt").read_text() == "old"
            assert (sd / "manifest.json").read_bytes() == manifest0
            assert st["runtime"]["state"] == "failed"
            assert st["runtime"].get("residual_unconfirmed") is True
            cand_pids = {p.get("pid") for p in new_rt.get("processes") or []}
            residual_pids = {r.get("pid")
                             for r in st["runtime"].get("residual_records") or []}
            assert cand_pids and cand_pids <= residual_pids
            marker = st.get("rollback_reconciliation")
            assert marker and marker.get("rollback_material_preserved") is True
            stages = list((sd / "tmp").glob("reload-*"))
            assert stages and any(
                (p / "rollback_material" / "backups.json").is_file()
                for p in stages)
            assert not pid_alive(old_pid)
        finally:
            real_stop(cfg, new_rt, "test_cleanup", session_dir=sd,
                      session_id=sid, display=new_rt.get("display"))


def test_unconfirmed_cleanup_reported_in_cancelled_and_formal_parked_responses(
        harness, monkeypatch, capsys):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import __main__ as cli_main
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    real_stop = sess.stop_runtime

    def residual_stop(cfg_, runtime_, reason_="stopped", **kw):
        res = real_stop(cfg_, runtime_, reason_, **kw)
        if reason_ == "runtime_start_failed":
            recs = [dict(p) for p in (runtime_.get("processes") or [])
                    if isinstance(p, dict)]
            return {"stopped": False, "residual_processes": recs,
                    "residual_records": recs, "residual_groups": [],
                    "killed": False}
        return res

    def raise_ki(*a, **kw):
        raise KeyboardInterrupt()

    monkeypatch.setattr(sess, "stop_runtime", residual_stop)
    monkeypatch.setattr(sess, "_confirm_watcher_registered", raise_ki)
    repo = make_repo(harness["authorized"], "cancel-residual",
                     {"label.txt": "cr"})
    rc = cli_main.main(["start", "--project", "project-a", "--attempt",
                        "attempt-a", "--worktree", str(repo)])
    out = capsys.readouterr().out
    env = json.loads(out.strip())
    assert rc == 130 and env["ok"] is False
    sid = env["identity"]["session_id"]
    assert SID_RE.match(sid)
    assert env["refusal"]["code"] == "cancelled"
    assert env["refusal"]["needs_reconciliation"] is True
    assert env["result"].get("cleanup_confirmed") is False
    assert env["result"].get("residuals_persisted") is True
    assert env["result"].get("residual_records")
    assert env["result"].get("residual_processes")
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("residual_unconfirmed") is True
    assert any(r.get("pid") == p.get("pid")
               for r in st["runtime"].get("residual_records") or []
               for p in st["runtime"].get("residual_processes") or [])
    assert all(not pid_alive(r["pid"]) for r in record_lines(harness)
               if r.get("kind") == "resident")

    # Reload formal demand after candidate launch plus unconfirmed candidate
    # shutdown must return parked with reconciliation facts, not drop them.
    repo2 = make_repo(harness["authorized"], "formal-residual",
                      {"label.txt": "old"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    manifest0 = (sd2 / "manifest.json").read_bytes()
    (repo2 / "label.txt").write_text("new")
    armed = {"v": False}
    real_formal = sess.check_formal_demand

    def formal_wrapper(cfg_):
        if armed["v"]:
            return {"formal_demand": True,
                    "blocked_by": "formal_render_owner",
                    "owner_kind": "active", "owner_id": "formal-res",
                    "detail": "formal demand after candidate launch"}
        return real_formal(cfg_)

    real_launch = sess._launch_runtime

    def launch_arm(*a, **kw):
        res = real_launch(*a, **kw)
        armed["v"] = True
        return res

    def residual_formal_stop(cfg_, runtime_, reason_="stopped", **kw):
        res = real_stop(cfg_, runtime_, reason_, **kw)
        if reason_ == "formal_demand":
            recs = [dict(p) for p in (runtime_.get("processes") or [])
                    if isinstance(p, dict)]
            return {"stopped": False, "residual_processes": recs,
                    "residual_records": recs, "residual_groups": [],
                    "killed": False}
        return res

    monkeypatch.setattr(sess, "check_formal_demand", formal_wrapper)
    monkeypatch.setattr(sess, "_launch_runtime", launch_arm)
    monkeypatch.setattr(sess, "stop_runtime", residual_formal_stop)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid2,
                                             reuse_cache=False))
    err = ei.value
    assert err.code == "formal_demand" and err.status == "parked"
    assert err.blocked_by == "formal_render_owner"
    assert err.needs_reconciliation is True
    assert err.extra.get("previous_generation_preserved") is False
    assert err.extra.get("cleanup_confirmed") is False
    assert err.extra.get("residuals_persisted") is True
    assert err.extra.get("residual_records")
    assert err.extra.get("residual_processes")
    st2 = read_state(harness, sid2)
    assert st2["generation"] == 1
    assert (sd2 / "source" / "label.txt").read_text() == "old"
    assert (sd2 / "manifest.json").read_bytes() == manifest0
    assert st2["runtime"].get("residual_unconfirmed") is True
    assert st2["runtime"].get("residual_records")
    assert all(not pid_alive(r["pid"]) for r in record_lines(harness)
               if r.get("kind") == "resident")


def test_start_refuses_godot_exit_during_final_ready_read(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "ready-read-exit",
                     {"label.txt": "rre"})
    saved_running = {"v": False}
    godot_pid = {"v": None}
    real_save = sess.save_state

    def save_spy(sdir_, session_):
        real_save(sdir_, session_)
        rt_ = session_.get("runtime") or {}
        if rt_.get("state") == "running" and not saved_running["v"]:
            saved_running["v"] = True
            godot = next((p for p in (rt_.get("processes") or [])
                          if isinstance(p, dict) and
                          p.get("role") == "godot"), None)
            if godot is not None:
                godot_pid["v"] = godot.get("pid")

    armed = {"v": False}
    killed = {"v": False}
    real_verify = sess.verify_process_record

    def verify_spy(rec, cfg_, sdir_, sid_, **kw):
        res = real_verify(rec, cfg_, sdir_, sid_, **kw)
        if saved_running["v"] and isinstance(rec, dict) and \
                rec.get("role") == "xvfb" and res.get("status") == "live":
            armed["v"] = True
        return res

    real_validate = sess.validate_no_symlink_ancestors

    def validate_spy(path, **kw):
        res = real_validate(path, **kw)
        if armed["v"] and not killed["v"] and Path(path).name == "ready.json":
            killed["v"] = True
            try:
                os.kill(godot_pid["v"], signal.SIGKILL)
            except OSError:
                pass
            wait_until(lambda: not pid_alive(godot_pid["v"]), timeout=2)
        return res

    stop_calls = []
    real_stop = sess.stop_runtime

    def stop_spy(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append(reason_)
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(sess, "save_state", save_spy)
    monkeypatch.setattr(sess, "verify_process_record", verify_spy)
    monkeypatch.setattr(sess, "validate_no_symlink_ancestors", validate_spy)
    monkeypatch.setattr(sess, "stop_runtime", stop_spy)
    before = len(record_lines(harness))
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_start(ctx, args)
    assert ei.value.code == "runtime_start_failed"
    assert armed["v"] is True and killed["v"] is True
    assert stop_calls and stop_calls[0] == "runtime_start_failed"
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")
    new_records = record_lines(harness)[before:]
    assert new_records
    assert all(not pid_alive(r["pid"]) for r in new_records
               if r.get("kind") == "resident")


def test_start_rechecks_envelope_liveness_before_deadline_success(
        harness, monkeypatch, capsys):
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview import __main__ as cli_main

    cfg = _inproc_cfg(monkeypatch, harness,
                      AITELIER_DEV_PREVIEW_START_WAIT_SEC="3.0")
    repo = make_repo(harness["authorized"], "envelope-delay",
                     {"label.txt": "ed"})
    real_ra = rt.runtime_alive
    delayed = {"v": False}

    def delayed_runtime_alive(*a, **kw):
        res = real_ra(*a, **kw)
        if not delayed["v"]:
            delayed["v"] = True
            time.sleep(3.3)
            return True
        return res

    monkeypatch.setattr(rt, "runtime_alive", delayed_runtime_alive)
    before = len(record_lines(harness))
    rc = cli_main.main(["start", "--project", "project-a", "--attempt",
                        "attempt-a", "--worktree", str(repo)])
    out = capsys.readouterr().out
    env = json.loads(out.strip())
    assert delayed["v"] is True
    assert rc != 0 and env["ok"] is False
    assert env["refusal"]["code"] == "runtime_start_failed"
    assert env["result"].get("runtime_started") is not True
    assert env["runtime"]["state"] == "failed"
    assert env["runtime"]["verified"] is False
    sid = env["identity"]["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")
    new_records = record_lines(harness)[before:]
    assert new_records
    assert all(not pid_alive(r["pid"]) for r in new_records
               if r.get("kind") == "resident")


def test_gl_stderr_read_interrupt_cleans_up_runtime(harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "gl-read-interrupt",
                     {"label.txt": "gli"})
    real_open = Path.open
    armed = {"v": False}

    def open_spy(self, mode="r", *a, **kw):
        if self.name == "stderr.log" and "b" in mode and "r" in mode and \
                not armed["v"]:
            armed["v"] = True
            raise KeyboardInterrupt()
        return real_open(self, mode, *a, **kw)

    stop_calls = []
    real_stop = rt.stop_runtime

    def stop_spy(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append(reason_)
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(Path, "open", open_spy)
    monkeypatch.setattr(rt, "stop_runtime", stop_spy)
    before = len(record_lines(harness))
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(KeyboardInterrupt):
        sess.cmd_start(ctx, args)
    assert armed["v"] is True
    assert "startup_cleanup" in stop_calls
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")
    assert st["runtime"].get("display")
    new_records = record_lines(harness)[before:]
    assert new_records
    assert all(not pid_alive(r["pid"]) for r in new_records
               if r.get("kind") == "resident")


def test_watcher_launch_interrupt_preserves_unconfirmed_child_residual(
        harness, monkeypatch):
    from subprocess import TimeoutExpired
    from aitelier.dev_preview import runtime as rt

    cfg = _inproc_cfg(monkeypatch, harness)
    sdir = harness["root"] / "watcher-int-sdir"
    for sub in (sdir, sdir / "tmp", sdir / "home"):
        sub.mkdir(parents=True, exist_ok=True)
    sid = "dp_" + "c" * 16

    class ModelPopen:
        def __init__(self, *a, **kw):
            self.pid = 424242
            self.returncode = None

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            raise TimeoutExpired(cmd="watcher", timeout=timeout)

    monkeypatch.setattr(rt.subprocess, "Popen",
                        lambda *a, **kw: ModelPopen())

    def record_ki(*a, **kw):
        raise KeyboardInterrupt()

    monkeypatch.setattr(rt, "_record_process", record_ki)
    fds_before = set(os.listdir("/proc/self/fd"))
    with pytest.raises(KeyboardInterrupt) as ki:
        rt.start_watcher(cfg, sdir, sid)
    assert not (set(os.listdir("/proc/self/fd")) - fds_before)
    extra = getattr(ki.value, "extra", {})
    recs = extra.get("residual_records") or []
    procs = extra.get("residual_processes") or []
    assert recs and any(r.get("role") == "watcher" and r.get("pid") == 424242
                        for r in recs)
    assert procs and any(r.get("role") == "watcher" and r.get("pid") == 424242
                         for r in procs)
    assert extra.get("cleanup_confirmed") is False
    assert getattr(ki.value, "needs_reconciliation", False) is True


def test_failed_cleanup_persists_display_for_residual_xvfb_stop(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    real_stop = sess.stop_runtime

    def unconfirmed_runtime_stop(runtime_):
        recs = [dict(p) for p in (runtime_.get("processes") or [])
                if isinstance(p, dict)]
        return {"stopped": False, "residual_processes": recs,
                "residual_records": recs, "residual_groups": [],
                "killed": False}

    def fail_confirm(*a, **kw):
        raise PreviewError("runtime_start_failed",
                           "injected registration failure",
                           status="failed", blocked_by="runtime_absent")

    # Failed registration leaves live residual processes (including Xvfb) with
    # the launch display persisted on the failed runtime.
    repo = make_repo(harness["authorized"], "display-reg-fail",
                     {"label.txt": "drf"})
    with monkeypatch.context() as m:
        def stop_unconfirmed(cfg_, runtime_, reason_="stopped", **kw):
            if reason_ == "runtime_start_failed":
                return unconfirmed_runtime_stop(runtime_)
            return real_stop(cfg_, runtime_, reason_, **kw)

        m.setattr(sess, "stop_runtime", stop_unconfirmed)
        m.setattr(sess, "_confirm_watcher_registered", fail_confirm)
        ctx = sess.CommandContext(cfg, "start")
        args = SimpleNamespace(project="project-a", attempt="attempt-a",
                               worktree=str(repo), untracked="include-nonignored",
                               runtime="windowed", reuse_cache=False)
        with pytest.raises(PreviewError):
            sess.cmd_start(ctx, args)
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("residual_unconfirmed") is True
    assert st["runtime"].get("display")
    xvfb_recs = [r for r in st["runtime"].get("residual_records") or []
                 if isinstance(r, dict) and r.get("role") == "xvfb"]
    assert xvfb_recs
    pids = {r.get("pid") for r in st["runtime"].get("residual_records") or []
            if isinstance(r.get("pid"), int)}
    assert pids and any(pid_alive(p) for p in pids)
    cp = cli(harness, "stop", sid)
    stop_env = parse_single(cp)
    assert cp.returncode == 0 and stop_env["ok"] is True, stop_env.get("refusal")
    assert stop_env["result"]["stopped"] is True
    assert all(not pid_alive(p) for p in pids)
    assert read_state(harness, sid)["runtime"]["state"] == "stopped"

    # Reload rollback with unconfirmed candidate shutdown also preserves the
    # candidate display so a later stop can signal residual Xvfb.
    repo2 = make_repo(harness["authorized"], "display-reload-fail",
                      {"label.txt": "old"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    (repo2 / "label.txt").write_text("new")
    armed = {"v": False}
    real_formal = sess.check_formal_demand

    def formal_wrapper(cfg_):
        if armed["v"]:
            return {"formal_demand": True,
                    "blocked_by": "formal_render_owner",
                    "owner_kind": "active", "owner_id": "formal-display",
                    "detail": "formal demand after candidate launch"}
        return real_formal(cfg_)

    real_launch = sess._launch_runtime

    def launch_arm(*a, **kw):
        res = real_launch(*a, **kw)
        armed["v"] = True
        return res

    with monkeypatch.context() as m:
        def stop_formal_unconfirmed(cfg_, runtime_, reason_="stopped", **kw):
            if reason_ == "formal_demand":
                return unconfirmed_runtime_stop(runtime_)
            return real_stop(cfg_, runtime_, reason_, **kw)

        m.setattr(sess, "check_formal_demand", formal_wrapper)
        m.setattr(sess, "_launch_runtime", launch_arm)
        m.setattr(sess, "stop_runtime", stop_formal_unconfirmed)
        ctx2 = sess.CommandContext(cfg, "reload")
        with pytest.raises(PreviewError) as ei:
            sess.cmd_reload(ctx2, SimpleNamespace(session_id=sid2,
                                                  reuse_cache=False))
    assert ei.value.code == "formal_demand" and ei.value.status == "parked"
    st2 = read_state(harness, sid2)
    assert st2["generation"] == 1
    assert st2["runtime"].get("residual_unconfirmed") is True
    assert st2["runtime"].get("display")
    xvfb2 = [r for r in st2["runtime"].get("residual_records") or []
             if isinstance(r, dict) and r.get("role") == "xvfb"]
    assert xvfb2
    pids2 = {r.get("pid") for r in st2["runtime"].get("residual_records") or []
             if isinstance(r.get("pid"), int)}
    assert pids2 and any(pid_alive(p) for p in pids2)
    cp2 = cli(harness, "stop", sid2)
    stop_env2 = parse_single(cp2)
    assert cp2.returncode == 0 and stop_env2["ok"] is True, stop_env2.get("refusal")
    assert stop_env2["result"]["stopped"] is True
    assert all(not pid_alive(p) for p in pids2)
    assert (sd2 / "source" / "label.txt").read_text() == "old"


def test_state_persistence_failure_reports_unconfirmed_residuals(
        harness, monkeypatch, capsys):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import __main__ as cli_main
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    real_save = sess.save_state
    real_stop = sess.stop_runtime

    def fail_failed_state_save(sdir_, session_):
        if (session_.get("runtime") or {}).get("state") == "failed":
            raise OSError("injected failed-state save OSError")
        return real_save(sdir_, session_)

    def unconfirmed_stop(cfg_, runtime_, reason_="stopped", **kw):
        res = real_stop(cfg_, runtime_, reason_, **kw)
        if reason_ == "runtime_start_failed":
            recs = [dict(p) for p in (runtime_.get("processes") or [])
                    if isinstance(p, dict)]
            return {"stopped": False, "residual_processes": recs,
                    "residual_records": recs, "residual_groups": [],
                    "killed": False}
        return res

    def raise_ki(*a, **kw):
        raise KeyboardInterrupt()

    monkeypatch.setattr(sess, "save_state", fail_failed_state_save)
    monkeypatch.setattr(sess, "stop_runtime", unconfirmed_stop)
    monkeypatch.setattr(sess, "_confirm_watcher_registered", raise_ki)
    repo = make_repo(harness["authorized"], "state-save-fail-start",
                     {"label.txt": "ssfs"})
    rc = cli_main.main(["start", "--project", "project-a", "--attempt",
                        "attempt-a", "--worktree", str(repo)])
    env = json.loads(capsys.readouterr().out.strip())
    assert rc == 130 and env["ok"] is False
    assert env["refusal"]["code"] != "internal_error"
    assert env["refusal"]["code"] == "cancelled"
    assert env["refusal"]["needs_reconciliation"] is True
    res = env["result"]
    assert res.get("residuals_persisted") is False
    assert res.get("state_persisted") is False
    assert res.get("persisted_generation") == 1
    assert res.get("persisted_runtime_state") == "running"
    assert "injected failed-state save OSError" in str(res.get("save_error"))
    assert res.get("cleanup_confirmed") is False
    assert res.get("residual_records") and res.get("residual_processes")
    sid = env["identity"]["session_id"]
    assert SID_RE.match(sid)
    disk = read_state(harness, sid)
    assert disk["runtime"]["state"] == "running"
    assert all(not pid_alive(r["pid"]) for r in record_lines(harness)
               if r.get("kind") == "resident")

    # Reload variant: rollback state write fails, so gen 2 remains on disk and
    # the response must not claim residuals were persisted.
    repo2 = make_repo(harness["authorized"], "state-save-fail-reload",
                      {"label.txt": "old"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    old_gen = read_state(harness, sid2)["generation"]
    (repo2 / "label.txt").write_text("new")
    fail_rollback = {"v": True}

    def fail_rollback_save(sdir_, session_):
        if fail_rollback["v"] and \
                int(session_.get("generation") or 0) == old_gen and \
                (session_.get("runtime") or {}).get("state") == "failed":
            fail_rollback["v"] = False
            raise OSError("injected rollback state OSError")
        return real_save(sdir_, session_)

    def fail_confirm(*a, **kw):
        raise PreviewError("runtime_start_failed",
                           "injected registration timeout",
                           status="failed", blocked_by="runtime_absent")

    with monkeypatch.context() as m:
        m.setattr(sess, "save_state", fail_rollback_save)
        m.setattr(sess, "stop_runtime", unconfirmed_stop)
        m.setattr(sess, "_confirm_watcher_registered", fail_confirm)
        ctx = sess.CommandContext(cfg, "reload")
        with pytest.raises(PreviewError) as ei:
            sess.cmd_reload(ctx, SimpleNamespace(session_id=sid2,
                                                 reuse_cache=False))
    err = ei.value
    assert err.code == "runtime_start_failed"
    assert err.needs_reconciliation is True
    assert err.extra.get("residuals_persisted") is False
    assert err.extra.get("state_persisted") is False
    assert err.extra.get("persisted_generation") == old_gen + 1
    assert err.extra.get("persisted_runtime_state") == "running"
    assert "injected rollback state OSError" in str(err.extra.get("save_error"))
    assert err.extra.get("residual_records") and \
        err.extra.get("residual_processes")
    assert any("state rollback" in str(e)
               for e in err.extra.get("rollback_errors") or [])
    disk2 = read_state(harness, sid2)
    assert disk2["generation"] == old_gen + 1
    assert disk2["runtime"]["state"] == "running"
    gen2_res = [r for r in record_lines(harness)
                if r.get("kind") == "resident" and
                r.get("env", {}).get("AITELIER_DEV_PREVIEW_GENERATION") == "2"]
    assert gen2_res and all(not pid_alive(r["pid"]) for r in gen2_res)


def test_reload_interrupted_initial_shutdown_persists_terminal_residual_state(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    for idx, kind in enumerate(("KeyboardInterrupt", "OSError")):
        repo = make_repo(harness["authorized"], f"reload-old-stop-{idx}",
                         {"label.txt": "old"})
        sid, _ = start_session(harness, repo)
        sd = session_dir(harness, sid)
        st0 = read_state(harness, sid)
        old_pids = {p["pid"] for p in st0["runtime"]["processes"]}
        manifest0 = (sd / "manifest.json").read_bytes()
        (repo / "label.txt").write_text("new")
        real_stop = sess.stop_runtime
        fired = {"v": False}

        def interrupting_stop(cfg_, runtime_, reason_="stopped", **kw):
            if reason_ == "reload" and not fired["v"]:
                fired["v"] = True
                real_stop(cfg_, runtime_, reason_, **kw)
                if kind == "KeyboardInterrupt":
                    raise KeyboardInterrupt()
                raise OSError("injected initial shutdown failure")
            return real_stop(cfg_, runtime_, reason_, **kw)

        with monkeypatch.context() as m:
            m.setattr(sess, "stop_runtime", interrupting_stop)
            ctx = sess.CommandContext(cfg, "reload")
            with pytest.raises(PreviewError) as ei:
                sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                                     reuse_cache=False))
        err = ei.value
        assert err.code == "reload_rollback_failed"
        assert err.needs_reconciliation is True
        assert err.extra.get("rollback_material_preserved") is True
        assert err.extra.get("state_persisted") is True
        assert any("old runtime shutdown interrupted" in str(e)
                   for e in err.extra.get("rollback_errors") or [])
        assert err.extra.get("residual_records") or \
            err.extra.get("residual_processes")
        st = read_state(harness, sid)
        assert st["generation"] == 1
        assert (sd / "source" / "label.txt").read_text() == "old"
        assert (sd / "manifest.json").read_bytes() == manifest0
        assert st["runtime"]["state"] == "failed"
        assert st["runtime"].get("residual_unconfirmed") is True
        res_pids = {r.get("pid")
                    for r in st["runtime"].get("residual_records") or []
                    if isinstance(r, dict)}
        assert old_pids & res_pids
        assert all(not pid_alive(p) for p in old_pids)
        marker = st.get("rollback_reconciliation")
        assert marker and marker.get("rollback_material_preserved") is True
        stages = list((sd / "tmp").glob("reload-*"))
        assert stages and any(
            (p / "rollback_material" / "backups.json").is_file()
            for p in stages)


def test_start_refuses_watcher_exit_during_final_ready_read(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    repo = make_repo(harness["authorized"], "watcher-ready-exit",
                     {"label.txt": "wre"})
    saved_running = {"v": False}
    watcher_pid = {"v": None}
    real_save = sess.save_state

    def save_spy(sdir_, session_):
        real_save(sdir_, session_)
        rt_ = session_.get("runtime") or {}
        if rt_.get("state") == "running" and not saved_running["v"]:
            saved_running["v"] = True
            watcher = next((p for p in (rt_.get("processes") or [])
                            if isinstance(p, dict) and
                            p.get("role") == "watcher"), None)
            if watcher is not None:
                watcher_pid["v"] = watcher.get("pid")

    armed_after_env = {"v": False}
    arm_kill = {"v": False}
    killed = {"v": False}
    real_base = sess.base_envelope

    def base_spy(*a, **kw):
        res = real_base(*a, **kw)
        if len(a) >= 2 and a[1] == "start":
            session_ = kw.get("session")
            if isinstance(session_, dict) and \
                    (session_.get("runtime") or {}).get("state") == "running":
                armed_after_env["v"] = True
        return res

    real_watcher_alive = sess.watcher_alive

    def watcher_spy(*a, **kw):
        res = real_watcher_alive(*a, **kw)
        if armed_after_env["v"] and res and not killed["v"]:
            arm_kill["v"] = True
        return res

    real_validate = sess.validate_no_symlink_ancestors

    def validate_spy(path, **kw):
        res = real_validate(path, **kw)
        if arm_kill["v"] and not killed["v"] and Path(path).name == "ready.json":
            killed["v"] = True
            try:
                os.kill(watcher_pid["v"], signal.SIGKILL)
            except OSError:
                pass
            wait_until(lambda: not pid_alive(watcher_pid["v"]), timeout=2)
        return res

    stop_calls = []
    real_stop = sess.stop_runtime

    def stop_spy(cfg_, runtime_, reason_="stopped", **kw):
        stop_calls.append(reason_)
        return real_stop(cfg_, runtime_, reason_, **kw)

    monkeypatch.setattr(sess, "save_state", save_spy)
    monkeypatch.setattr(sess, "base_envelope", base_spy)
    monkeypatch.setattr(sess, "watcher_alive", watcher_spy)
    monkeypatch.setattr(sess, "validate_no_symlink_ancestors", validate_spy)
    monkeypatch.setattr(sess, "stop_runtime", stop_spy)
    before = len(record_lines(harness))
    ctx = sess.CommandContext(cfg, "start")
    args = SimpleNamespace(project="project-a", attempt="attempt-a",
                           worktree=str(repo), untracked="include-nonignored",
                           runtime="windowed", reuse_cache=False)
    with pytest.raises(PreviewError) as ei:
        sess.cmd_start(ctx, args)
    assert ei.value.code == "runtime_start_failed"
    assert armed_after_env["v"] is True
    assert arm_kill["v"] is True and killed["v"] is True
    assert stop_calls and stop_calls[0] == "runtime_start_failed"
    sid = ctx.session["session_id"]
    st = read_state(harness, sid)
    assert st["runtime"]["state"] == "failed"
    assert st["runtime"].get("processes") == []
    assert not st["runtime"].get("residual_unconfirmed")
    new_records = record_lines(harness)[before:]
    assert new_records
    assert all(not pid_alive(r["pid"]) for r in new_records
               if r.get("kind") == "resident")


def test_reload_refuses_envelope_runtime_death_and_delayed_deadline(
        harness, monkeypatch):
    from types import SimpleNamespace
    from aitelier.dev_preview import session as sess
    from aitelier.dev_preview import runtime as rt
    from aitelier.dev_preview.config import PreviewError

    cfg = _inproc_cfg(monkeypatch, harness)
    real_ra = rt.runtime_alive

    # Reload envelope-time runtime death must roll back/refuse, not return ok.
    repo = make_repo(harness["authorized"], "reload-env-death",
                     {"label.txt": "old"})
    sid, _ = start_session(harness, repo)
    sd = session_dir(harness, sid)
    manifest0 = (sd / "manifest.json").read_bytes()
    (repo / "label.txt").write_text("new")
    killed = {"v": False}

    def killing_ra(runtime_, *a, **kw):
        res = real_ra(runtime_, *a, **kw)
        godot = next((p for p in (runtime_.get("processes") or [])
                      if isinstance(p, dict) and p.get("role") == "godot"), None)
        if not killed["v"] and runtime_.get("state") == "running" and godot:
            killed["v"] = True
            try:
                os.kill(godot["pid"], signal.SIGKILL)
            except OSError:
                pass
            wait_until(lambda: not pid_alive(godot["pid"]), timeout=2)
            return False
        return res

    monkeypatch.setattr(rt, "runtime_alive", killing_ra)
    ctx = sess.CommandContext(cfg, "reload")
    with pytest.raises(PreviewError) as ei:
        sess.cmd_reload(ctx, SimpleNamespace(session_id=sid,
                                             reuse_cache=False))
    assert killed["v"] is True
    assert ei.value.code == "runtime_start_failed"
    st = read_state(harness, sid)
    assert st["generation"] == 1
    assert (sd / "source" / "label.txt").read_text() == "old"
    assert (sd / "manifest.json").read_bytes() == manifest0
    gen2_res = [r for r in record_lines(harness)
                if r.get("kind") == "resident" and
                r.get("env", {}).get("AITELIER_DEV_PREVIEW_GENERATION") == "2"]
    assert gen2_res and all(not pid_alive(r["pid"]) for r in gen2_res)

    # Reload envelope check delayed past the registration deadline must refuse.
    repo2 = make_repo(harness["authorized"], "reload-env-delay",
                      {"label.txt": "old"})
    sid2, _ = start_session(harness, repo2)
    sd2 = session_dir(harness, sid2)
    (repo2 / "label.txt").write_text("new")
    cfg_delay = _inproc_cfg(
        monkeypatch, harness, AITELIER_DEV_PREVIEW_START_WAIT_SEC="3.0")
    delayed = {"v": False}

    def delayed_ra(runtime_, *a, **kw):
        res = real_ra(runtime_, *a, **kw)
        if not delayed["v"] and runtime_.get("state") == "running":
            delayed["v"] = True
            time.sleep(3.3)
            return True
        return res

    monkeypatch.setattr(rt, "runtime_alive", delayed_ra)
    ctx2 = sess.CommandContext(cfg_delay, "reload")
    with pytest.raises(PreviewError) as ei2:
        sess.cmd_reload(ctx2, SimpleNamespace(session_id=sid2,
                                              reuse_cache=False))
    assert delayed["v"] is True
    assert ei2.value.code == "runtime_start_failed"
    st2 = read_state(harness, sid2)
    assert st2["generation"] == 1
    assert (sd2 / "source" / "label.txt").read_text() == "old"
    gen2_res2 = [r for r in record_lines(harness)
                 if r.get("kind") == "resident" and
                 r.get("env", {}).get("AITELIER_DEV_PREVIEW_GENERATION") == "2"]
    assert gen2_res2 and all(not pid_alive(r["pid"]) for r in gen2_res2)
