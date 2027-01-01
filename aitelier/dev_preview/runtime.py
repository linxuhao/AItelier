"""Engine runtime, check/cache, private display/process group and observation."""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
import uuid
import zlib
from pathlib import Path

from . import (CACHE_FORMAT_VERSION, PROBE_AUTOLOAD_LINE, PROBE_FILENAME)
from .config import (MAX_TIMEOUT_SEC, Config, PreviewError, _canonical_path,
                     _path_with_physical_parent)
from .envelope import (bounded_text, json_bytes, sha256_bytes, sha256_file, utc_iso,
                       validate_no_symlink_ancestors, write_private_dir,
                       write_private_file)
from .slots import FormalPark, boot_id, proc_identity, recorded_process_status
from .source import (Manifest, inject_probe_bytes, stage_manifest,
                     strip_probe_bytes)

REPO_ROOT = Path(__file__).resolve().parents[2]
_SUBPROCESS_POPEN = subprocess.Popen

_GL_DEVICE_RE = re.compile(r"Using Device:\s*(.+)")
_SCRIPT_ERR = re.compile(r"^SCRIPT ERROR:\s*(.*)")
_USER_ERR = re.compile(r"^(?:USER )?ERROR:\s*(.*)")
_FAILED_LOAD = re.compile(r'^ERROR: Failed to load script "(res://[^"]+)"')
_AT = re.compile(r"^\s*at:\s*(.*?)\s*\((.+?):(\d+)\)")

_COMPILE_PHASES = ("cold_import", "warm_import", "explicit_reparse")

# Explicit re-parse over every parent .gd on a bare SceneTree (mirrored from
# docker/godot/godot_harness.py:_PARSE_ALL_GD; parse errors only gate).
_PARSE_ALL_GD_TEMPLATE = """extends SceneTree
const _PROBE_NAME := "__PROBE_NAME__"
func _walk(dir_path: String, out: Array) -> void:
\tvar d := DirAccess.open(dir_path)
\tif d == null:
\t\treturn
\td.include_hidden = true
\td.list_dir_begin()
\tvar n := d.get_next()
\twhile n != "":
\t\tif d.is_link(n):
\t\t\tn = d.get_next()
\t\t\tcontinue
\t\tif d.current_is_dir():
\t\t\tvar sub := dir_path.path_join(n)
\t\t\tif n != ".godot" and n != ".git" and not FileAccess.file_exists(sub.path_join(".gdignore")) and not FileAccess.file_exists(sub.path_join("project.godot")):
\t\t\t\t_walk(sub, out)
\t\telif n.ends_with(".gd") and n != _PROBE_NAME:
\t\t\tout.append(dir_path.path_join(n))
\t\tn = d.get_next()
\td.list_dir_end()

func _init() -> void:
\tvar files: Array = []
\t_walk("res://", files)
\tvar loaded := 0
\tfor f in files:
\t\tvar r = ResourceLoader.load(f)
\t\tif r == null:
\t\t\tpush_error("Failed to load script \\"%s\\"" % f)
\t\telse:
\t\t\tloaded += 1
\tprint("PARSE_ALL_LOADED=%d/%d" % [loaded, files.size()])
\tquit()
"""


def _parse_all_source(probe_name: str) -> str:
    return _PARSE_ALL_GD_TEMPLATE.replace("__PROBE_NAME__", probe_name)

_HARNESS_CACHE: dict = {"loaded": False, "module": None}


def _maybe_harness():
    """Optional /srv/godot_harness.py helper reuse; never required."""
    if _HARNESS_CACHE["loaded"]:
        return _HARNESS_CACHE["module"]
    _HARNESS_CACHE["loaded"] = True
    path = Path("/srv/godot_harness.py")
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_aitelier_preview_harness", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _HARNESS_CACHE["module"] = mod
    except Exception:
        _HARNESS_CACHE["module"] = None
    return _HARNESS_CACHE["module"]


def parse_errors(stderr: str) -> list[dict]:
    harness = _maybe_harness()
    if harness is not None and callable(getattr(harness, "_parse_errors", None)):
        try:
            return harness._parse_errors(stderr)
        except Exception:
            pass
    lines = stderr.splitlines()
    out: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _SCRIPT_ERR.match(line)
        failed = _FAILED_LOAD.match(line)
        kind = msg = None
        if m:
            kind = "parse" if "Parse Error" in m.group(1) else "runtime"
            msg = m.group(1)
        elif failed:
            kind = "load"
            msg = f'Failed to load script "{failed.group(1)}"'
        elif _USER_ERR.match(line):
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            at = _AT.match(nxt)
            if at and at.group(1).strip().startswith("push_error"):
                kind, msg = "push_error", _USER_ERR.match(line).group(1)
        if kind is None:
            i += 1
            continue
        file = loc_line = None
        if i + 1 < len(lines):
            at = _AT.match(lines[i + 1])
            if at and at.group(2).startswith("res://"):
                file, loc_line = at.group(2), int(at.group(3))
                i += 1
        out.append({"kind": kind, "msg": (msg or "").strip(), "file": file,
                    "line": loc_line})
        i += 1
    return out


# ── minimal allowlisted subprocess environments ─────────────────────────────
def minimal_base_env() -> dict:
    """Only non-secret executable/runtime basics; never arbitrary worker env."""
    return {
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
    }


def _private_home_env(home: Path) -> dict:
    xdg_data = home / ".local" / "share"
    xdg_config = home / ".config"
    xdg_cache = home / ".cache"
    for p in (home, xdg_data, xdg_config, xdg_cache):
        write_private_dir(p)
    return {"HOME": str(home), "XDG_DATA_HOME": str(xdg_data),
            "XDG_CONFIG_HOME": str(xdg_config), "XDG_CACHE_HOME": str(xdg_cache)}


def private_session_env(cfg: Config, session_dir: Path) -> dict:
    """Minimal private engine env: no inherited tokens/credentials/worker env."""
    env = minimal_base_env()
    env.update({
        "HOME": str(session_dir / "home"),
        "XDG_DATA_HOME": str(session_dir / "xdg" / "data"),
        "XDG_CONFIG_HOME": str(session_dir / "xdg" / "config"),
        "XDG_CACHE_HOME": str(session_dir / "xdg" / "cache"),
        "TMPDIR": str(session_dir / "tmp"),
        "XDG_RUNTIME_DIR": str(session_dir / "tmp"),
        "LIBGL_ALWAYS_SOFTWARE": "1",
        "GODOT_RENDER_BACKEND": "cpu",
    })
    return env


def _real_dir_strict(path: Path) -> bool:
    """True only for an existing real directory with no symlink ancestors."""
    try:
        abs_path = Path(os.path.abspath(str(path)))
        st = os.lstat(abs_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
        return os.path.realpath(str(abs_path)) == str(abs_path)
    except OSError:
        return False


def create_session_layout(session_dir: Path) -> None:
    try:
        write_private_dir(session_dir)
        if not _real_dir_strict(session_dir):
            raise OSError("session directory has a symlinked ancestor")
        for sub in ("source", "home", "xdg/data", "xdg/config", "xdg/cache",
                    "tmp", "logs", "evidence", "cache", "tmp/control"):
            write_private_dir(session_dir / sub)
            if not _real_dir_strict(session_dir / sub):
                raise OSError(f"session layout path is not real: {sub}")
    except OSError as exc:
        raise PreviewError(
            "session_layout_invalid",
            f"session layout path is not a real directory chain: {exc}",
            status="failed", blocked_by="source_boundary") from exc


def _open_log_append(session_dir: Path, name: str) -> int:
    """Open a session log for append without following symlinks/ancestors."""
    if not _real_dir_strict(session_dir):
        raise OSError("session directory is not a real directory")
    logs = session_dir / "logs"
    if not _real_dir_strict(logs):
        raise OSError("session logs directory is not a real directory")
    dirfd = os.open(str(logs), os.O_RDONLY | os.O_DIRECTORY |
                    os.O_NOFOLLOW | os.O_CLOEXEC)
    fd = -1
    try:
        try:
            lst = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            lst = None
        if lst is not None and (not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1):
            raise OSError(f"log file is not a private regular file: {name}")
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND |
                     os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dirfd)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            raise OSError(f"log file is not a private regular file: {name}")
        if lst is not None and (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise OSError(f"log file changed while opening: {name}")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    finally:
        os.close(dirfd)


def _open_log_file(session_dir: Path, name: str):
    """Wrap _open_log_append so an interruption cannot leak the raw fd."""
    fd = _open_log_append(session_dir, name)
    try:
        return os.fdopen(fd, "ab", buffering=0)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _clean_control_dir(control_dir: Path) -> None:
    """Remove regular/symlink control entries via a validated directory fd."""
    if not _real_dir_strict(control_dir):
        raise OSError("control directory is not a real directory")
    fd = os.open(str(control_dir), os.O_RDONLY | os.O_DIRECTORY |
                 os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fst = os.fstat(fd)
        lst = os.lstat(control_dir)
        if not stat.S_ISDIR(fst.st_mode) or \
                (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise OSError("control directory changed while validating")
        for entry in os.scandir(fd):
            try:
                est = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(est.st_mode) or stat.S_ISLNK(est.st_mode):
                try:
                    os.unlink(entry.name, dir_fd=fd)
                except OSError:
                    pass
    finally:
        os.close(fd)


# ── engine/cache identity ───────────────────────────────────────────────────
def engine_identity(cfg: Config) -> dict:
    version = "unknown"
    env = minimal_base_env()
    env["HOME"] = "/tmp"
    try:
        cp = subprocess.run([cfg.godot_bin, "--version"], capture_output=True,
                            timeout=10, env=env)
        first = (cp.stdout or cp.stderr or b"").decode("utf-8", "replace").strip()
        if first:
            version = first.splitlines()[0].strip()[:80]
    except (OSError, subprocess.TimeoutExpired):
        version = "unknown"
    digest = cfg.engine_image_digest
    if not digest:
        resolved = shutil.which(cfg.godot_bin) or cfg.godot_bin
        p = Path(resolved)
        try:
            if p.is_file() and not p.is_symlink():
                digest = sha256_file(p)
            elif p.is_file():
                digest = sha256_file(Path(os.path.realpath(p)))
            else:
                digest = sha256_bytes(str(cfg.godot_bin).encode())
        except OSError:
            digest = sha256_bytes(str(cfg.godot_bin).encode())
    return {"engine_version": version, "engine_digest": digest}


def cache_identity(cfg: Config, project_config_sha256: str) -> dict:
    engine = engine_identity(cfg)
    ident = {
        "cache_format": CACHE_FORMAT_VERSION,
        "engine_version": engine["engine_version"],
        "engine_digest": engine["engine_digest"],
        "project_config_sha256": project_config_sha256,
    }
    return {"cache_key": sha256_bytes(json_bytes(ident)), **ident}


_PREVIEW_PROBE_GD = r'''extends Node
# AItelier dev-preview resident probe (session copy only).
var _dir: String = OS.get_environment("AITELIER_DEV_PREVIEW_CONTROL_DIR")
var _gen: int = int(OS.get_environment("AITELIER_DEV_PREVIEW_GENERATION"))
var _frames: int = 0
var _busy: bool = false
var _request: Dictionary = {}
var _request_path: String = ""
var _actions: Array = []
var _action_index: int = 0
var _wait_left: int = 0
var _capture_path: String = ""
var _capture_wait: bool = false
var _request_inputs: Array = []
var _captures: Array = []

func _ready() -> void:
	RenderingServer.frame_post_draw.connect(_on_post_draw)
	_write_ready()

func _write_ready() -> void:
	if _dir == "":
		return
	var f := FileAccess.open(_dir.path_join("ready.json"), FileAccess.WRITE)
	if f != null:
		f.store_string(JSON.stringify({"pid": OS.get_process_id(), "generation": _gen,
			"version": Engine.get_version_info().get("string", "unknown")}))
		f.close()

func _process(_delta: float) -> void:
	_frames += 1
	if not _busy:
		_poll_request()
		return
	if _wait_left > 0:
		_wait_left -= 1
		if _wait_left > 0:
			return
		_action_index += 1
		return
	if _capture_wait:
		return
	if _action_index < _actions.size():
		_run_action(_actions[_action_index])
		return
	_finish_request()

func _poll_request() -> void:
	if _dir == "":
		return
	var d := DirAccess.open(_dir)
	if d == null:
		return
	d.list_dir_begin()
	var name := d.get_next()
	var found := ""
	while name != "":
		if name.ends_with(".request.json"):
			found = name
			break
		name = d.get_next()
	d.list_dir_end()
	if found == "":
		return
	var path := _dir.path_join(found)
	var text := FileAccess.get_file_as_string(path)
	if text == "":
		return
	var parsed = JSON.parse_string(text)
	if typeof(parsed) != TYPE_DICTIONARY:
		return
	_request = parsed
	_request_path = path
	if int(_request.get("generation", -1)) != _gen:
		_write_reply({"ok": false, "reply_id": str(_request.get("id", "")),
			"error": "generation mismatch", "generation": _gen,
			"pid": OS.get_process_id()})
		_cleanup_request()
		return
	_actions = _request.get("actions", [])
	if typeof(_actions) != TYPE_ARRAY:
		_actions = []
	_action_index = 0
	_wait_left = 0
	_capture_path = ""
	_capture_wait = false
	_request_inputs = []
	_captures = []
	_busy = true

func _cleanup_request() -> void:
	if _request_path != "":
		DirAccess.remove_absolute(_request_path)
	_request_path = ""
	_request = {}
	_actions = []
	_action_index = 0
	_wait_left = 0
	_capture_path = ""
	_capture_wait = false
	_busy = false

func _run_action(a) -> void:
	if typeof(a) != TYPE_DICTIONARY:
		_action_index += 1
		return
	var kind := str(a.get("type", ""))
	if kind == "mouse_move":
		var pos := Vector2(float(a.get("x", 0)), float(a.get("y", 0)))
		Input.warp_mouse(pos)
		var ev := InputEventMouseMotion.new()
		ev.position = pos
		ev.global_position = pos
		Input.parse_input_event(ev)
		_request_inputs.append({"type": "mouse_move", "x": pos.x, "y": pos.y})
		_action_index += 1
	elif kind == "mouse_click":
		var pos2 := Vector2(float(a.get("x", 0)), float(a.get("y", 0)))
		var btn := MOUSE_BUTTON_LEFT
		var bname := str(a.get("button", "left"))
		if bname == "right":
			btn = MOUSE_BUTTON_RIGHT
		elif bname == "middle":
			btn = MOUSE_BUTTON_MIDDLE
		Input.warp_mouse(pos2)
		for pressed in [true, false]:
			var ev2 := InputEventMouseButton.new()
			ev2.position = pos2
			ev2.global_position = pos2
			ev2.button_index = btn
			ev2.pressed = pressed
			Input.parse_input_event(ev2)
		_request_inputs.append({"type": "mouse_click", "x": pos2.x, "y": pos2.y, "button": bname})
		_action_index += 1
	elif kind == "key":
		var keyname := str(a.get("key", ""))
		var code := OS.find_keycode_from_string(keyname)
		for pressed2 in [true, false]:
			var ev3 := InputEventKey.new()
			ev3.keycode = code
			ev3.physical_keycode = code
			ev3.pressed = pressed2
			Input.parse_input_event(ev3)
		_request_inputs.append({"type": "key", "key": keyname})
		_action_index += 1
	elif kind == "touch":
		var pos3 := Vector2(float(a.get("x", 0)), float(a.get("y", 0)))
		var phase := str(a.get("phase", "press"))
		var ev4 := InputEventScreenTouch.new()
		ev4.index = int(a.get("index", 0))
		ev4.position = pos3
		ev4.pressed = phase != "release"
		Input.parse_input_event(ev4)
		_request_inputs.append({"type": "touch", "x": pos3.x, "y": pos3.y, "phase": phase})
		_action_index += 1
	elif kind == "wait_frames":
		_wait_left = max(1, int(a.get("frames", 1)))
	elif kind == "look":
		_capture_path = str(a.get("capture_path", ""))
		if _capture_path == "":
			_captures.append({"path": "", "error": "missing capture path"})
			_action_index += 1
			return
		_capture_wait = true
	else:
		_request_inputs.append({"type": "unsupported", "kind": kind})
		_action_index += 1

func _on_post_draw() -> void:
	if not _busy or not _capture_wait:
		return
	var path := _capture_path
	_capture_path = ""
	_capture_wait = false
	var img := get_viewport().get_texture().get_image()
	if img == null:
		_captures.append({"path": path, "error": "no viewport texture"})
	else:
		var err := img.save_png(path)
		if err != OK:
			_captures.append({"path": path, "error": "save_png failed: %d" % err})
		else:
			_captures.append({"path": path, "width": img.get_width(),
				"height": img.get_height()})
	_action_index += 1

func _walk(node: Node, acc: Dictionary) -> void:
	if node != self and node.get_script() != null:
		var vars := {}
		for p in node.get_property_list():
			if p.usage & PROPERTY_USAGE_SCRIPT_VARIABLE:
				var v = node.get(p.name)
				match typeof(v):
					TYPE_INT, TYPE_FLOAT, TYPE_BOOL, TYPE_STRING:
						vars[str(p.name)] = v
					TYPE_VECTOR2:
						vars[str(p.name)] = [v.x, v.y]
		if not vars.is_empty():
			acc[str(node.get_path())] = {"class": node.get_class(), "vars": vars}
	for c in node.get_children():
		_walk(c, acc)

func _finish_request() -> void:
	var nodes := {}
	_walk(get_tree().get_root(), nodes)
	var reply := {
		"ok": true,
		"reply_id": str(_request.get("id", "")),
		"pid": OS.get_process_id(),
		"generation": _gen,
		"frames": _frames,
		"inputs": _request_inputs,
		"captures": _captures,
		"state": {"frames": _frames, "generation": _gen, "nodes": nodes},
	}
	_write_reply(reply)
	_cleanup_request()

func _write_reply(payload: Dictionary) -> void:
	if _dir == "":
		return
	var rid := str(payload.get("reply_id", ""))
	if rid == "":
		rid = str(_request.get("id", "unknown"))
	var path := _dir.path_join(rid + ".reply.json")
	var f := FileAccess.open(path, FileAccess.WRITE)
	if f != null:
		f.store_string(JSON.stringify(payload))
		f.close()
'''


def install_probe(source_dir: Path) -> None:
    """Inject the preview autoload into the SESSION copy (never the worktree)."""
    probe = source_dir / PROBE_FILENAME
    write_private_file(probe, _PREVIEW_PROBE_GD.encode("utf-8"))
    pg = source_dir / "project.godot"
    if not pg.is_file():
        return
    raw = pg.read_bytes()
    injected = inject_probe_bytes(raw)
    if injected != raw:
        write_private_file(pg, injected)


def strip_probe_text(text: str) -> str:
    """Remove the probe line without normalizing CRLF/LF byte content."""
    return strip_probe_bytes(text.encode("utf-8")).decode("utf-8")


def copy_source_for_check(session_dir: Path) -> tuple[Path, Path]:
    """Private staged copy of the current session generation without probe files."""
    stage = session_dir / "tmp" / ("check-" + uuid.uuid4().hex[:10])
    write_private_dir(stage)
    src = session_dir / "source"
    dst = stage / "proj"
    def ignore(directory, names):
        here = Path(directory)
        return [n for n in names if n in (".godot", ".git") or
                (here == src and n == PROBE_FILENAME) or (here / n).is_symlink()]
    shutil.copytree(src, dst, ignore=ignore)
    pg = dst / "project.godot"
    if pg.is_file():
        raw = pg.read_bytes()
        stripped = strip_probe_bytes(raw)
        if stripped != raw:
            write_private_file(pg, stripped)
    return stage, dst


# ── compile / import / web export ───────────────────────────────────────────
def _validate_timeout(value, name: str) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise PreviewError("config_invalid", f"{name} must be finite bounded",
                           blocked_by="not_authorized") from exc
    if not math.isfinite(value) or value <= 0 or value > MAX_TIMEOUT_SEC:
        raise PreviewError(
            "config_invalid",
            f"{name} must be finite in (0, {int(MAX_TIMEOUT_SEC)}]",
            blocked_by="not_authorized")
    return value


def _run_engine(cfg: Config, args: list[str], env: dict, timeout: float,
                cwd: Path | None = None) -> subprocess.CompletedProcess:
    timeout = _validate_timeout(timeout, "engine timeout")
    try:
        return subprocess.run([cfg.godot_bin, *args], capture_output=True,
                              timeout=timeout, env=env, cwd=str(cwd) if cwd else None)
    except FileNotFoundError as exc:
        raise PreviewError("runtime_absent", "GODOT_BIN is not available",
                           status="failed", blocked_by="runtime_absent") from exc
    except subprocess.TimeoutExpired as exc:
        raise PreviewError("compile_timeout",
                           f"engine invocation timed out after {timeout}s",
                           status="failed", blocked_by="runtime_absent") from exc


def _import_timeout(cfg: Config) -> float:
    raw = getattr(cfg, "import_timeout_sec",
                  os.environ.get("AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC", "120"))
    return _validate_timeout(raw, "import timeout")


def _dedupe_errors(errors: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in errors:
        key = (e.get("kind"), e.get("file"), e.get("line"), e.get("msg"))
        if key not in seen:
            seen.add(key)
            out.append(e)
    out.sort(key=lambda e: (e.get("kind") != "parse", str(e.get("file") or "")))
    return out


def _run_explicit_reparse(cfg: Config, env: dict, proj_root: Path,
                          timeout: float) -> subprocess.CompletedProcess:
    # Never clobber an existing project file named __parse_all.gd: use a
    # unique probe filename and remove only the probe we created.
    for _ in range(20):
        probe_name = "__aitelier_parse_all_" + uuid.uuid4().hex[:12] + ".gd"
        probe = proj_root / probe_name
        if not os.path.lexists(probe):
            break
    else:
        raise PreviewError("compile_failed", "could not allocate reparse probe",
                           status="failed", blocked_by="compile_failed")
    probe.write_text(_parse_all_source(probe_name), encoding="utf-8")
    try:
        return _run_engine(
            cfg, ["--headless", "--path", str(proj_root), "--script",
                  "res://" + probe_name], env, timeout)
    finally:
        try:
            if os.path.lexists(probe) and not probe.is_symlink():
                probe.unlink()
        except OSError:
            pass


def _run_compile_phases(cfg: Config, stage_dir: Path, proj_root: Path,
                        timeout: float | None = None, *,
                        cold_diagnostic: bool = True) -> dict:
    """Run headless engine phases on one staged tree with a private HOME.

    The cold import is diagnostic only and never gates; the authoritative
    ``--import`` and the explicit ``--script`` reparse gate compile/import
    results.  A cache-reuse reload skips the cold diagnostic entirely.
    """
    timeout = timeout or _import_timeout(cfg)
    timeout = _validate_timeout(timeout, "import timeout")
    home = stage_dir / "home"
    env = private_session_env(cfg, stage_dir)
    env.update(_private_home_env(home))
    env.pop("DISPLAY", None)
    cold = None
    if cold_diagnostic:
        cold = _run_engine(
            cfg, ["--headless", "--path", str(proj_root), "--import"],
            env, timeout)
    warm = _run_engine(cfg, ["--headless", "--path", str(proj_root), "--import"],
                       env, timeout)
    reparse = _run_explicit_reparse(cfg, env, proj_root, timeout)
    warm_err = (warm.stderr or b"").decode("utf-8", "replace")
    cold_err = ((cold.stderr or b"").decode("utf-8", "replace")
                if cold is not None else "")
    reparse_err = (reparse.stderr or b"").decode("utf-8", "replace")
    reparse_out = (reparse.stdout or b"").decode("utf-8", "replace")
    warm_errors = [e for e in parse_errors(warm_err)
                   if e.get("kind") in ("parse", "load")]
    warm_exec_errors: list[dict] = []
    if warm.returncode < 0:
        warm_exec_errors.append({
            "kind": "execution", "file": None, "line": None,
            "msg": f"warm import was killed by signal {-warm.returncode}"})
    elif warm.returncode != 0 and not warm_errors:
        warm_exec_errors.append({
            "kind": "engine", "file": None, "line": None,
            "msg": f"godot --import exited {warm.returncode}"})
    reparse_parse = [e for e in parse_errors(reparse_err)
                     if e.get("kind") == "parse"]
    loaded_ok = -1
    loaded_total = -1
    marker_re = re.compile(r"^PARSE_ALL_LOADED=(\d+)/(\d+)\s*$")
    for line in reparse_out.splitlines():
        m = marker_re.match(line.strip())
        if m:
            loaded_ok = int(m.group(1))
            loaded_total = int(m.group(2))
    reparse_exit = "exited" if reparse.returncode >= 0 else "signaled"
    reparse_exec_errors: list[dict] = []
    if reparse.returncode != 0:
        msg = (f"explicit reparse was killed by signal {-reparse.returncode}"
               if reparse.returncode < 0 else
               f"explicit reparse exited with code {reparse.returncode}")
        reparse_exec_errors.append({"kind": "execution", "file": None,
                                    "line": None, "msg": msg})
    if loaded_ok < 0:
        reparse_exec_errors.append({
            "kind": "execution", "file": None, "line": None,
            "msg": "explicit reparse never reported PARSE_ALL_LOADED"})
    reparse_complete = (reparse.returncode == 0 and loaded_ok >= 0)
    warm_complete = warm.returncode == 0
    if cold is not None:
        cold_phase = {
            "returncode": cold.returncode,
            "outcome": "exited" if cold.returncode >= 0 else "signaled",
            "diagnostic_errors_ignored":
                len([e for e in parse_errors(cold_err)
                     if e.get("kind") in ("parse", "load")])}
    else:
        cold_phase = {"returncode": None, "outcome": "skipped",
                      "diagnostic_errors_ignored": 0}
    phases = {
        "cold_import": cold_phase,
        "warm_import": {"returncode": warm.returncode,
                        "outcome": "exited" if warm.returncode >= 0 else "signaled",
                        "complete": warm_complete},
        "explicit_reparse": {"returncode": reparse.returncode,
                             "outcome": reparse_exit,
                             "scripts_loaded": loaded_ok,
                             "scripts_total": loaded_total,
                             "complete": reparse_complete},
    }
    return {
        "cold": cold, "warm": warm, "reparse": reparse,
        "warm_err": warm_err, "warm_errors": warm_errors,
        "warm_exec_errors": warm_exec_errors,
        "reparse_parse": reparse_parse,
        "reparse_exec_errors": reparse_exec_errors,
        "reparse_complete": reparse_complete,
        "warm_complete": warm_complete,
        "phases": phases,
    }


def compile_staged(cfg: Config, stage_dir: Path, proj_root: Path,
                   timeout: float | None = None) -> dict:
    """Cold diagnostic import + authoritative warm import + explicit reparse.

    Mirrors godot_harness.compile_project: the cold import is diagnostic only
    and never gates; warm import parse/load errors and explicit ``--script``
    parse errors (load failures ignored) gate; explicit reparse must exit 0 and
    print the PARSE_ALL_LOADED completion marker; deduped res:// file+line.
    """
    core = _run_compile_phases(cfg, stage_dir, proj_root, timeout,
                               cold_diagnostic=True)
    errors = list(core["warm_errors"]) + list(core["warm_exec_errors"])
    errors += core["reparse_parse"]
    errors = _dedupe_errors(errors)
    errors += core["reparse_exec_errors"]
    errors = _dedupe_errors(errors)
    passed = bool(not errors and core["warm"].returncode == 0 and
                  core["reparse_complete"])
    return {
        "compile_ok": passed,
        "errors": errors[:32],
        "returncode": core["warm"].returncode,
        "phases": core["phases"],
        "stderr_tail": bounded_text(core["warm_err"], 1024),
        "stdout_tail": bounded_text(
            (core["warm"].stdout or b"").decode("utf-8", "replace"), 512),
    }


def compile_candidate_tree(cfg: Config, stage_dir: Path, proj_root: Path,
                           *, include_cold: bool,
                           timeout: float | None = None) -> dict:
    """Authoritative gating import + explicit reparse on one candidate tree.

    A cache-reuse reload skips the cold diagnostic import (include_cold=False)
    so only two headless calls run; the fresh-cache path keeps the cold
    diagnostic non-gating in front of the same authoritative phases.  Parse,
    preload-only and reparse faults are compile failures; a non-zero import
    with no parse/load errors stays an import failure (source_boundary).
    """
    core = _run_compile_phases(cfg, stage_dir, proj_root, timeout,
                               cold_diagnostic=include_cold)
    compile_errors = _dedupe_errors(
        list(core["warm_errors"]) + list(core["reparse_parse"]) +
        list(core["reparse_exec_errors"]))
    stdout_tail = bounded_text(
        (core["warm"].stdout or b"").decode("utf-8", "replace"), 512)
    if compile_errors:
        return {
            "ok": False, "kind": "compile_failed",
            "errors": compile_errors[:32],
            "import_returncode": core["warm"].returncode,
            "phases": core["phases"],
            "stderr_tail": bounded_text(core["warm_err"], 1024),
            "stdout_tail": stdout_tail,
        }
    if core["warm"].returncode != 0:
        return {
            "ok": False, "kind": "import_failed",
            "errors": [],
            "import_returncode": core["warm"].returncode,
            "phases": core["phases"],
            "stderr_tail": bounded_text(core["warm_err"], 1024),
        }
    if not core["reparse_complete"]:
        err = {"kind": "execution", "file": None, "line": None,
               "msg": "explicit reparse did not complete"}
        return {
            "ok": False, "kind": "compile_failed", "errors": [err],
            "import_returncode": core["warm"].returncode,
            "phases": core["phases"],
            "stderr_tail": bounded_text(core["warm_err"], 1024),
            "stdout_tail": stdout_tail,
        }
    return {
        "ok": True, "kind": "ok", "errors": [],
        "import_returncode": core["warm"].returncode,
        "phases": core["phases"],
        "stderr_tail": bounded_text(core["warm_err"], 1024),
        "stdout_tail": stdout_tail,
    }


def import_session(cfg: Config, session_dir: Path, generation: int,
                   timeout: float | None = None) -> dict:
    timeout = timeout or _import_timeout(cfg)
    env = private_session_env(cfg, session_dir)
    env.pop("DISPLAY", None)
    source = session_dir / "source"
    cp = _run_engine(cfg, ["--headless", "--path", str(source), "--import"],
                     env, timeout)
    err = (cp.stderr or b"").decode("utf-8", "replace")
    errors = [e for e in parse_errors(err) if e.get("kind") in ("parse", "load")]
    if cp.returncode != 0 or errors:
        raise PreviewError(
            "import_failed", "private import failed: " + (
                errors[0].get("msg") if errors else f"exited {cp.returncode}"),
            status="failed", blocked_by="source_boundary",
            extra={"errors": errors[:8]})
    return {"returncode": cp.returncode}


def import_tree(cfg: Config, tree_root: Path, stage_dir: Path, home_dir: Path,
                timeout: float | None = None) -> dict:
    """Import a candidate tree inside private staging (never committed source)."""
    timeout = timeout or _import_timeout(cfg)
    write_private_dir(stage_dir / "tmp")
    env = private_session_env(cfg, stage_dir)
    env.update(_private_home_env(home_dir))
    env.pop("DISPLAY", None)
    cp = _run_engine(cfg, ["--headless", "--path", str(tree_root), "--import"],
                     env, timeout)
    err = (cp.stderr or b"").decode("utf-8", "replace")
    errors = [e for e in parse_errors(err) if e.get("kind") in ("parse", "load")]
    if cp.returncode != 0 or errors:
        raise PreviewError(
            "import_failed", "candidate import failed: " + (
                errors[0].get("msg") if errors else f"exited {cp.returncode}"),
            status="failed", blocked_by="source_boundary",
            extra={"errors": errors[:8]})
    return {"returncode": cp.returncode}


def _require_safe_path(path: Path, *, include_self: bool = False) -> None:
    try:
        validate_no_symlink_ancestors(path, include_self=include_self)
    except OSError as exc:
        raise PreviewError(
            "path_boundary_refused",
            f"unsafe path refused before effect: {exc}",
            status="failed", blocked_by="source_boundary") from exc


def _safe_unlink(path: Path) -> None:
    try:
        validate_no_symlink_ancestors(path, include_self=False)
    except OSError:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _open_exclusive_temp(directory: Path, prefix: str):
    """Create an unpredictable O_EXCL|O_NOFOLLOW temp file in a safe dir."""
    _require_safe_path(directory, include_self=True)
    last_exc = None
    for _ in range(100):
        path = directory / f"{prefix}-{secrets.token_hex(16)}"
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            os.fchmod(fd, 0o600)
            return path, os.fdopen(fd, "wb")
        except FileExistsError as exc:
            last_exc = exc
            continue
    raise OSError(f"could not allocate unique temp file: {last_exc}")


def _unseal_and_remove(root: Path) -> None:
    """Remove a private tree without following symlinks or chmod'ing targets."""
    _require_safe_path(root, include_self=False)

    def _rec(p: Path) -> None:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode):
            try:
                os.unlink(p)
            except OSError:
                pass
            return
        if stat.S_ISDIR(st.st_mode):
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
            try:
                entries = list(os.scandir(p))
            except OSError:
                entries = []
            for entry in entries:
                _rec(Path(entry.path))
            try:
                os.rmdir(p)
            except OSError:
                pass
            return
        if stat.S_ISREG(st.st_mode):
            # Never chmod a shared inode through a hard link; remove only this
            # directory entry and leave external link permissions untouched.
            if st.st_nlink == 1:
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        try:
            os.unlink(p)
        except OSError:
            pass

    try:
        if os.path.lexists(root):
            _rec(root)
    except OSError:
        pass


def _seal_cache_tree(root: Path) -> None:
    """Make a cache tree read-only; never chmod a symlink target."""
    _require_safe_path(root, include_self=False)
    if not root.exists() or root.is_symlink():
        return
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False,
                                                  followlinks=False):
        here = Path(dirpath)
        try:
            if stat.S_ISDIR(os.lstat(here).st_mode):
                os.chmod(here, 0o555)
        except OSError:
            pass
        for name in filenames:
            p = here / name
            try:
                st = os.lstat(p)
                if stat.S_ISREG(st.st_mode):
                    os.chmod(p, 0o444)
            except OSError:
                pass


def _cache_invalid(detail: str) -> PreviewError:
    return PreviewError("cache_invalid", detail, status="failed",
                        blocked_by="runtime_absent")


def _validate_tree_no_symlinks(root: Path, *, ignore_tmp: bool = False) -> None:
    try:
        validate_no_symlink_ancestors(root, include_self=True)
        root_st = os.lstat(root)
    except OSError as exc:
        raise _cache_invalid("cache tree is unreadable or unsafe") from exc
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise _cache_invalid("cache tree must be a real directory")

    def rec(p: Path) -> None:
        try:
            entries = list(os.scandir(p))
        except OSError as exc:
            raise _cache_invalid("cache tree is unreadable") from exc
        for entry in entries:
            child = Path(entry.path)
            try:
                st = os.lstat(child)
            except OSError as exc:
                raise _cache_invalid("cache entry is unreadable") from exc
            if stat.S_ISLNK(st.st_mode):
                raise _cache_invalid("symlink in cache tree is refused")
            if stat.S_ISDIR(st.st_mode):
                rec(child)
            elif stat.S_ISREG(st.st_mode):
                if ignore_tmp and entry.name.endswith(".tmp"):
                    continue
                if st.st_nlink != 1:
                    raise _cache_invalid("hard-linked cache file is refused")
            else:
                raise _cache_invalid("non-regular cache entry is refused")
    rec(root)


def _copy_regular_tree(src: Path, dst: Path, *, ignore_tmp: bool = False) -> None:
    """Safe recursive copy creating new regular files; never follows symlinks."""
    _validate_tree_no_symlinks(src, ignore_tmp=ignore_tmp)
    write_private_dir(dst)

    def rec(s: Path, d: Path) -> None:
        for entry in os.scandir(s):
            if ignore_tmp and entry.name.endswith(".tmp"):
                continue
            sp = Path(entry.path)
            dp = d / entry.name
            st = os.lstat(sp)
            if stat.S_ISDIR(st.st_mode):
                write_private_dir(dp)
                rec(sp, dp)
            elif stat.S_ISREG(st.st_mode):
                fd = os.open(str(sp), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    with os.fdopen(fd, "rb") as fh:
                        data = fh.read()
                except BaseException:
                    raise
                mode = 0o700 if (st.st_mode & 0o111) else 0o600
                write_private_file(dp, data, mode)
            else:
                raise _cache_invalid("non-regular cache entry is refused")
    rec(src, dst)


def _copy_cache_tree(src: Path, dst: Path) -> None:
    """Validate source first, then replace dst with a private safe copy."""
    _validate_tree_no_symlinks(src)
    _unseal_and_remove(dst)
    try:
        _copy_regular_tree(src, dst)
    except BaseException:
        _unseal_and_remove(dst)
        raise


def populate_cache_tree(cache_dir: Path, tree_root: Path, identity: dict) -> None:
    """Build a sealed cache entry (godot_cache + identity.json) in `cache_dir`."""
    src = tree_root / ".godot"
    if src.exists():
        _validate_tree_no_symlinks(src)
    _unseal_and_remove(cache_dir)
    write_private_dir(cache_dir)
    entry = cache_dir / "godot_cache"
    if src.is_dir() and not src.is_symlink():
        _copy_regular_tree(src, entry, ignore_tmp=True)
    else:
        write_private_dir(entry)
    _seal_cache_tree(entry)
    write_private_file(cache_dir / "identity.json",
                       json.dumps(identity, sort_keys=True).encode("utf-8"))


def populate_cache(cfg: Config, session_dir: Path, identity: dict) -> None:
    cache_root = session_dir / "cache"
    write_private_dir(cache_root)
    entry = cache_root / "godot_cache"
    src = session_dir / "source" / ".godot"
    if src.exists():
        _validate_tree_no_symlinks(src)
    _unseal_and_remove(entry)
    if src.is_dir() and not src.is_symlink():
        _copy_regular_tree(src, entry, ignore_tmp=True)
    else:
        write_private_dir(entry)
    _seal_cache_tree(entry)
    write_private_file(cache_root / "identity.json",
                       json.dumps(identity, sort_keys=True).encode("utf-8"))


def read_cache_identity(session_dir: Path) -> dict | None:
    ident_path = session_dir / "cache" / "identity.json"
    try:
        st = os.lstat(ident_path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None
    try:
        data = json.loads(ident_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _cache_mismatch_error(target: dict, prev_key) -> PreviewError:
    return PreviewError(
        "cache_identity_mismatch",
        "explicit cache reuse refused: cache identity mismatch",
        blocked_by="cache_identity_mismatch", status="refused",
        error="cache identity mismatch",
        extra={"identity_mismatch": True,
               "code": "cache_identity_mismatch",
               "cache_key": target["cache_key"],
               "previous_cache_key": prev_key,
               "engine_version": target["engine_version"],
               "engine_digest": target["engine_digest"],
               "project_config_sha256": target["project_config_sha256"],
               "cache_format": target["cache_format"]})


def resolve_session_cache(cfg: Config, session_dir: Path, manifest: Manifest,
                          *, reuse_requested: bool) -> dict:
    """Reuse only under exact cache identity; explicit mismatch refuses zero-effect."""
    target = cache_identity(cfg, manifest.project_config_sha256)
    cache_root = session_dir / "cache"
    prev = read_cache_identity(session_dir)
    prev_key = prev.get("cache_key") if isinstance(prev, dict) else None
    entry = cache_root / "godot_cache"
    if reuse_requested and prev_key is not None and \
            prev_key != target["cache_key"]:
        # Zero effect: no copy, no import, no cache/source mutation.
        raise _cache_mismatch_error(target, prev_key)
    if prev_key and prev_key == target["cache_key"] and entry.is_dir() and \
            not entry.is_symlink():
        _copy_cache_tree(entry, session_dir / "source" / ".godot")
        return {"cache_key": target["cache_key"], "reused": True,
                "fresh_import": False, "import_ran": False,
                "requested_reuse": bool(reuse_requested),
                "identity_mismatch": False, "code": None,
                "engine_version": target["engine_version"],
                "engine_digest": target["engine_digest"],
                "project_config_sha256": target["project_config_sha256"],
                "cache_format": target["cache_format"]}
    _unseal_and_remove(session_dir / "source" / ".godot")
    _unseal_and_remove(cache_root / "godot_cache")
    try:
        ip = cache_root / "identity.json"
        if os.path.lexists(ip):
            os.unlink(ip)
    except OSError:
        pass
    import_session(cfg, session_dir, 0)
    populate_cache(cfg, session_dir, target)
    return {"cache_key": target["cache_key"], "reused": False,
            "fresh_import": True, "import_ran": True,
            "requested_reuse": bool(reuse_requested),
            "identity_mismatch": False, "code": None,
            "previous_cache_key": prev_key,
            "engine_version": target["engine_version"],
            "engine_digest": target["engine_digest"],
            "project_config_sha256": target["project_config_sha256"],
            "cache_format": target["cache_format"]}


def prepare_candidate_cache(cfg: Config, session_dir: Path, manifest: Manifest,
                            candidate_root: Path, stage_dir: Path,
                            cache_new_dir: Path, *, reuse_requested: bool) -> dict:
    """Resolve the cache, gate one staged candidate tree, and seal cache_new.

    The candidate tree already has the preview probe installed.  A reusable
    sealed cache is copied into ``candidate_root/.godot`` BEFORE the
    authoritative import, so the reuse path runs only two headless calls
    (authoritative gating ``--import`` + explicit gating reparse) and skips the
    cold diagnostic import.  Without a reusable cache the cold diagnostic import
    stays non-gating before the authoritative import + reparse on the same tree
    (three calls).  ``cache_new`` and the committed ``source/.godot`` both derive
    from this one candidate tree's ``.godot``; explicit reuse with a differing
    key refuses before any copy/import/cache build.
    """
    target = cache_identity(cfg, manifest.project_config_sha256)
    prev = read_cache_identity(session_dir)
    prev_key = prev.get("cache_key") if isinstance(prev, dict) else None
    if reuse_requested and prev_key is not None and \
            prev_key != target["cache_key"]:
        raise _cache_mismatch_error(target, prev_key)
    old_entry = session_dir / "cache" / "godot_cache"
    reuse = bool(prev_key and prev_key == target["cache_key"] and
                 old_entry.is_dir() and not old_entry.is_symlink())
    if reuse:
        _copy_cache_tree(old_entry, candidate_root / ".godot")
    else:
        _unseal_and_remove(candidate_root / ".godot")
    res = compile_candidate_tree(cfg, stage_dir, candidate_root,
                                 include_cold=not reuse)
    if res["kind"] == "compile_failed":
        first = res["errors"][0] if res["errors"] else {}
        loc = f" at {first['file']}:{first.get('line')}" if first.get("file") else ""
        raise PreviewError(
            "compile_failed",
            f"reload refused{loc}: {first.get('msg', 'unknown error')}",
            status="failed", blocked_by="compile_failed",
            extra={"compile_ok": False, "errors": res["errors"],
                   "phases": res.get("phases"),
                   "cache_reused": reuse, "fresh_import": not reuse,
                   "import_ran": True})
    if res["kind"] == "import_failed":
        raise PreviewError(
            "import_failed",
            "candidate import failed: exited "
            f"{res.get('import_returncode')}",
            status="failed", blocked_by="source_boundary",
            extra={"errors": res.get("errors") or [],
                   "phases": res.get("phases"),
                   "cache_reused": reuse, "fresh_import": not reuse,
                   "import_ran": True})
    populate_cache_tree(cache_new_dir, candidate_root, target)
    return {"cache_key": target["cache_key"], "reused": reuse,
            "fresh_import": not reuse, "import_ran": True,
            "requested_reuse": bool(reuse_requested),
            "identity_mismatch": False, "code": None,
            "previous_cache_key": prev_key,
            "engine_version": target["engine_version"],
            "engine_digest": target["engine_digest"],
            "project_config_sha256": target["project_config_sha256"],
            "cache_format": target["cache_format"]}


def prepare_web_templates(cfg: Config, home: Path) -> str | None:
    """Copy installed read-only Web export templates into private HOME.

    Never symlinks to the shared template directory (which is recursively
    writable in the image); the private copy is read-only and session-local.
    """
    raw = cfg.export_templates_dir
    if not raw:
        return None
    source = Path(raw)
    if source == Path(source.anchor or "/"):
        return None
    try:
        src_st = os.lstat(source)
    except OSError:
        return None
    if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISDIR(src_st.st_mode):
        return None
    target = home / ".local" / "share" / "godot" / "export_templates"
    try:
        write_private_dir(target.parent)
        _unseal_and_remove(target)
        _copy_regular_tree(source, target)
        # Seal the private copy read-only (dirs 0555 after contents).
        def seal(p: Path) -> None:
            for entry in os.scandir(p):
                child = Path(entry.path)
                st = os.lstat(child)
                if stat.S_ISDIR(st.st_mode):
                    seal(child)
                    os.chmod(child, 0o555)
                elif stat.S_ISREG(st.st_mode):
                    os.chmod(child, 0o555 if (st.st_mode & 0o111) else 0o444)
        seal(target)
        os.chmod(target, 0o555)
    except (OSError, PreviewError):
        _unseal_and_remove(target)
        return None
    return str(target)


def _terminate_own_child(proc: subprocess.Popen) -> None:
    """Terminate only the export child this process spawned (own group)."""
    if proc.poll() is not None:
        return
    pid = proc.pid
    if isinstance(pid, int) and pid > 1 and pid != os.getpgrp():
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            if isinstance(pid, int) and pid > 1 and pid != os.getpgrp():
                os.killpg(pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _slot_lost_error() -> PreviewError:
    return PreviewError(
        "slot_lost", "preview slot lease is no longer owned",
        blocked_by="preview_render_slot", status="refused",
        error="preview slot lease lost")


def run_web_export(cfg: Config, session_dir: Path, proj_root: Path,
                   stage_home: Path, *, cancel=None, formal_check=None,
                   lease_check=None) -> dict:
    timeout = _validate_timeout(
        getattr(cfg, "web_timeout_sec",
                os.environ.get("AITELIER_DEV_PREVIEW_WEB_TIMEOUT_SEC", "180")),
        "web timeout")
    if lease_check is not None and not lease_check():
        raise _slot_lost_error()
    out_dir = session_dir / "evidence" / "web"
    _require_safe_path(out_dir, include_self=False)
    if lease_check is not None and not lease_check():
        raise _slot_lost_error()
    _unseal_and_remove(out_dir)
    write_private_dir(out_dir)
    templates = prepare_web_templates(cfg, stage_home)
    env = private_session_env(cfg, session_dir)
    env.update(_private_home_env(stage_home))
    env.pop("DISPLAY", None)
    out_file = out_dir / "index.html"
    tmp = session_dir / "tmp"
    write_private_dir(tmp)
    _require_safe_path(tmp, include_self=True)
    out_path = err_path = None
    out_handle = err_handle = None
    cmd = [cfg.godot_bin, "--headless", "--path", str(proj_root),
           "--export-release", "Web", str(out_file)]
    started = time.monotonic()
    last_formal = 0.0
    if lease_check is not None and not lease_check():
        _unseal_and_remove(out_dir)
        raise _slot_lost_error()
    try:
        try:
            out_path, out_handle = _open_exclusive_temp(tmp, "web-export-out")
            err_path, err_handle = _open_exclusive_temp(tmp, "web-export-err")
        except BaseException:
            for p in (out_path, err_path):
                if p is not None:
                    _safe_unlink(p)
            raise
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                    stdout=out_handle, stderr=err_handle,
                                    process_group=0, close_fds=True, env=env)
        except FileNotFoundError as exc:
            _unseal_and_remove(out_dir)
            raise PreviewError("runtime_absent", "GODOT_BIN is not available",
                               status="failed", blocked_by="runtime_absent") from exc
    finally:
        for handle in (out_handle, err_handle):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
    try:
        while proc.poll() is None:
            now = time.monotonic()
            if lease_check is not None and not lease_check():
                _terminate_own_child(proc)
                _unseal_and_remove(out_dir)
                raise _slot_lost_error()
            if cancel is not None and cancel.is_set():
                _terminate_own_child(proc)
                _unseal_and_remove(out_dir)
                raise RequestCancelled()
            if formal_check is not None and now - last_formal >= cfg.formal_poll_sec:
                last_formal = now
                formal = formal_check()
                if formal.get("formal_demand"):
                    _terminate_own_child(proc)
                    _unseal_and_remove(out_dir)
                    raise FormalPark(formal, waited_sec=now - started,
                                     wait_timeout_sec=timeout)
            if now - started >= timeout:
                _terminate_own_child(proc)
                _unseal_and_remove(out_dir)
                raise PreviewError(
                    "web_export_timeout",
                    f"Web export timed out after {timeout}s",
                    status="failed", blocked_by="runtime_absent")
            time.sleep(min(0.05, cfg.formal_poll_sec))
        returncode = proc.returncode
    finally:
        if proc.poll() is None:
            _terminate_own_child(proc)
    if lease_check is not None and not lease_check():
        _unseal_and_remove(out_dir)
        raise _slot_lost_error()
    err = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
    files = []
    total_files = 0
    if out_dir.is_dir():
        for p in sorted(out_dir.rglob("*")):
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                total_files += 1
                if len(files) < 16:
                    rel = p.relative_to(out_dir).as_posix()
                    files.append({"name": rel, "bytes": st.st_size,
                                  "sha256": sha256_file(p)})
    exported = (returncode == 0 and out_file.is_file() and
                not out_file.is_symlink())
    if lease_check is not None and not lease_check():
        _unseal_and_remove(out_dir)
        raise _slot_lost_error()
    result = {"exported": exported, "returncode": returncode,
              "dir": str(out_dir), "files": files, "published": False,
              "templates_visible": bool(templates),
              "truncated": total_files > len(files)}
    if not exported:
        result["stderr_tail"] = bounded_text(err, 512)
    for p in (out_path, err_path):
        if p is not None:
            _safe_unlink(p)
    return result


# ── render backend / private display / process group ────────────────────────
def ensure_render_backend(cfg: Config) -> dict:
    if cfg.render_backend != "gpu":
        return {"render_backend": "cpu", "render_gl_device": None}
    dri = Path(os.environ.get("GODOT_DRI_DIR", "/dev/dri"))
    node = None
    try:
        nodes = sorted(dri.glob("renderD*"))
    except OSError as exc:
        raise PreviewError("render_backend_unavailable",
                           f"GPU requested but /dev/dri is unreadable: {exc}",
                           status="failed", blocked_by="runtime_absent") from exc
    for cand in nodes:
        try:
            fd = os.open(cand, os.O_RDWR | os.O_CLOEXEC)
            os.close(fd)
            node = str(cand)
            break
        except OSError:
            continue
    if node is None:
        raise PreviewError("render_backend_unavailable",
                           "GPU requested but no render node is openable; refusing silent CPU pass",
                           status="failed", blocked_by="runtime_absent")
    raise PreviewError("render_backend_unavailable",
                       "GPU preview backend is not implemented in V0; use cpu",
                       status="failed", blocked_by="runtime_absent")


def _choose_display(session_id: str) -> str:
    base = int(hashlib.sha256(session_id.encode()).hexdigest()[:8], 16) % 800
    for offset in range(900):
        n = 100 + ((base + offset) % 900)
        if not Path(f"/tmp/.X{n}-lock").exists() and \
                not Path(f"/tmp/.X11-unix/X{n}").exists():
            return f":{n}"
    return ":99"


# ── verified own-process control ────────────────────────────────────────────
def _proc_stat(pid: int) -> dict | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except (OSError, UnicodeDecodeError):
        return None
    try:
        tail = raw[raw.rindex(")") + 2:].split()
        return {"state": tail[0], "pgrp": int(tail[2]),
                "start_ticks": tail[19]}
    except (ValueError, IndexError):
        return None


def _proc_cmdline(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return []
    except OSError:
        return None
    parts = [p.decode("utf-8", "replace") for p in raw.split(b"\x00")]
    while parts and parts[-1] == "":
        parts.pop()
    return parts


def process_expected_markers(record, cfg, session_dir, session_id, *,
                             display=None) -> list[str] | None:
    """Independently derive ownership markers from session/expected executable."""
    if not isinstance(record, dict):
        return None
    role = record.get("role")
    if role == "godot":
        if cfg is None or not getattr(cfg, "godot_bin", None) or session_dir is None:
            return None
        return [str(cfg.godot_bin), "--path", str(Path(session_dir) / "source")]
    if role == "xvfb":
        if cfg is None or not getattr(cfg, "xvfb_bin", None):
            return None
        if not isinstance(display, str) or not re.match(r"^:\d+$", display):
            return None
        return [str(cfg.xvfb_bin), display]
    if role == "watcher":
        if not session_id:
            return None
        return [sys.executable, "aitelier.dev_preview", "_watch", str(session_id)]
    return None


def verify_process_record(record, cfg=None, session_dir=None, session_id=None, *,
                          display=None, runtime=None) -> dict:
    """Prove a recorded process is OUR live process before ever signalling it.

    Expected cmdline markers are derived from the session id/source path and
    configured executables, never from the mutable process record itself.
    """
    if not isinstance(record, dict):
        return {"status": "unknown", "reason": "invalid process record"}
    role = record.get("role")
    if role == "process_group":
        pgid = record.get("pgid")
        if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1 or \
                pgid == os.getpgrp():
            return {"status": "unknown", "reason": "invalid recorded process group"}
        members = _proc_group_members(pgid)
        if members is None:
            return {"status": "unknown",
                    "reason": "process group scan unreadable"}
        if not members:
            return {"status": "gone", "reason": ""}
        return {"status": "unknown",
                "reason": "group descendants remain",
                "members": members[:16]}
    if role not in ("godot", "xvfb", "watcher"):
        return {"status": "unknown", "reason": "unknown recorded role"}
    if role == "xvfb":
        rec_display = record.get("display")
        if isinstance(rec_display, str) and re.match(r"^:\d+$", rec_display):
            display = rec_display
        elif display is None and isinstance(runtime, dict):
            display = runtime.get("display")
    pid = record.get("pid")
    pgid = record.get("pgid")
    ticks = record.get("process_start_ticks")
    rboot = record.get("boot_id")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid == os.getpid():
        return {"status": "unknown", "reason": "invalid recorded pid"}
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1 or \
            pgid == os.getpgrp():
        return {"status": "unknown", "reason": "invalid recorded pgid"}
    current = boot_id()
    if not rboot or not current or rboot == "unknown" or rboot != current:
        return {"status": "unknown", "reason": "boot id unavailable or mismatched"}
    if not isinstance(ticks, str) or not ticks:
        return {"status": "unknown", "reason": "missing process start identity"}
    info = _proc_stat(pid)
    if info is None:
        if not Path(f"/proc/{pid}").exists():
            return {"status": "gone", "reason": ""}
        return {"status": "unknown", "reason": "process stat unreadable"}
    if info["state"] == "Z":
        return {"status": "gone", "reason": ""}
    if info["start_ticks"] != ticks:
        return {"status": "gone", "reason": "recorded process gone (pid reused)"}
    if info["pgrp"] != pgid:
        return {"status": "unknown", "reason": "process group membership mismatch"}
    if _proc_stat(pid) is None or not Path(f"/proc/{pid}").exists():
        return {"status": "gone", "reason": ""}
    cmd = _proc_cmdline(pid)
    if cmd is None:
        return {"status": "unknown", "reason": "cmdline unreadable"}
    if not cmd:
        # During exit_mm Linux clears /proc/<pid>/cmdline briefly while the
        # task is still non-zombie.  Retry briefly so an exiting own process is
        # classified 'gone' instead of transient 'unknown'.
        for _ in range(8):
            time.sleep(0.005)
            info2 = _proc_stat(pid)
            if info2 is None or info2["state"] == "Z" or \
                    info2["start_ticks"] != ticks or \
                    not Path(f"/proc/{pid}").exists():
                return {"status": "gone", "reason": ""}
            cmd = _proc_cmdline(pid)
            if cmd:
                break
        if not cmd:
            return {"status": "unknown", "reason": "cmdline empty while exiting"}
    markers = process_expected_markers(record, cfg, session_dir, session_id,
                                       display=display)
    if not markers or any(not isinstance(m, str) or not m for m in markers):
        return {"status": "unknown", "reason": "missing independent ownership context"}
    if any(m not in cmd for m in markers):
        return {"status": "unknown", "reason": "cmdline does not match expected role"}
    return {"status": "live", "reason": ""}


def _record_process(role: str, proc: subprocess.Popen, pgid: int) -> dict:
    info = proc_identity(proc.pid)
    return {"role": role, "pid": proc.pid, "pgid": pgid,
            "boot_id": boot_id(),
            "process_start_ticks": info["start_ticks"] if info else None}


def _proc_group_members(pgid: int) -> list[int] | None:
    """Non-zombie pids in group `pgid`; None when the scan is unreadable."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1 or \
            pgid == os.getpgrp():
        return []
    members = []
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid == os.getpid():
            continue
        try:
            raw = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, UnicodeDecodeError):
            return None
        try:
            tail = raw[raw.rindex(")") + 2:].split()
            state = tail[0]
            pgrp = int(tail[2])
        except (ValueError, IndexError):
            return None
        if state != "Z" and pgrp == pgid:
            members.append(pid)
    return sorted(members)


def _signal_authorized(cfg, procs, statuses, authorized_groups, sig,
                       session_dir, session_id, display) -> bool:
    killed = False
    # Re-verify immediately before signalling; any unknown member cancels all
    # group-wide signals (never signal an unverified group target).
    current = {}
    for i, p in enumerate(procs):
        current[i] = verify_process_record(
            p, cfg, session_dir, session_id, display=display)
    any_unknown = any(v["status"] == "unknown" for v in current.values())
    groups_now = set()
    if not any_unknown:
        # Authorization must still hold at signalling time: the group leader
        # (and every member record) must revalidate as live right now.  A
        # live->gone transition due to PID reuse / exit must never killpg.
        for pgid in authorized_groups:
            if len(statuses) != len(procs):
                continue
            leaders = []
            for i, p in enumerate(procs):
                if p.get("pid") == pgid and p.get("pgid") == pgid and \
                        p.get("role") in ("xvfb", "godot", "watcher"):
                    leaders.append(i)
            if not leaders:
                continue
            if all(statuses[i]["status"] == "live" and
                   current[i]["status"] == "live" for i in leaders):
                groups_now.add(pgid)
    for pgid in sorted(groups_now):
        try:
            os.killpg(pgid, sig)
            killed = True
        except OSError:
            pass
    for i, p in enumerate(procs):
        if current[i]["status"] != "live":
            continue
        pid = p.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or \
                pid == os.getpid():
            continue
        if p.get("pid") == p.get("pgid") and p.get("pgid") in groups_now:
            continue
        try:
            os.kill(pid, sig)
            killed = True
        except OSError:
            pass
    return killed


def _stop_records(cfg, procs, session_dir, session_id, reason, *,
                  display=None, extra_pgids=None) -> dict:
    """Stop only independently-verified own processes and confirm groups empty."""
    if not isinstance(procs, list):
        procs = []
    procs = [p for p in procs if isinstance(p, dict)]
    extra_pgids = [g for g in (extra_pgids or []) if isinstance(g, int) and
                   not isinstance(g, bool) and g > 1 and g != os.getpgrp()]
    if not procs and not extra_pgids:
        return {"stopped": True, "residual_processes": [], "residual_records": [],
                "residual_groups": [], "killed": False}
    if session_dir is None or session_id is None or cfg is None:
        residual_records = []
        residual = []
        for p in procs:
            rec = dict(p)
            rec["status"] = "unknown"
            rec["reason"] = "missing session verification context"
            residual_records.append(rec)
            residual.append({"pid": p.get("pid"), "role": p.get("role"),
                             "status": "unknown",
                             "reason": "missing session verification context"})
        return {"stopped": not residual,
                "residual_processes": residual,
                "residual_records": residual_records,
                "residual_groups": [], "killed": False}

    def verify_all():
        return [verify_process_record(p, cfg, session_dir, session_id,
                                      display=display) for p in procs]

    initial = verify_all()
    any_unknown = any(v["status"] == "unknown" for v in initial)
    recorded_pgids = set(extra_pgids)
    for p in procs:
        pgid = p.get("pgid")
        if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 1 and \
                pgid != os.getpgrp():
            recorded_pgids.add(pgid)
    authorized_groups: set[int] = set()
    if not any_unknown:
        for pgid in recorded_pgids:
            leaders = [i for i, p in enumerate(procs)
                       if initial[i]["status"] == "live" and
                       p.get("pid") == pgid and p.get("pgid") == pgid and
                       p.get("role") in ("xvfb", "godot", "watcher")]
            if leaders:
                authorized_groups.add(pgid)

    def any_live() -> bool:
        return any(v["status"] == "live" for v in verify_all())

    def any_group_members() -> bool:
        if not authorized_groups:
            return False
        for g in authorized_groups:
            members = _proc_group_members(g)
            if members is None or members:
                return True
        return False

    killed = _signal_authorized(cfg, procs, initial, authorized_groups,
                                signal.SIGTERM, session_dir, session_id, display)
    deadline = time.monotonic() + cfg.stop_wait_sec
    while time.monotonic() < deadline and (any_live() or any_group_members()):
        time.sleep(0.05)
    if any_live() or any_group_members():
        killed = _signal_authorized(cfg, procs, verify_all(), authorized_groups,
                                    signal.SIGKILL, session_dir, session_id,
                                    display) or killed
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (any_live() or any_group_members()):
            time.sleep(0.05)

    final = verify_all()
    residual_records = []
    residual = []
    residual_pgids = set()
    for i, p in enumerate(procs):
        v = final[i]
        if v["status"] == "gone":
            continue
        rec = dict(p)
        rec["status"] = v["status"]
        rec["reason"] = v["reason"]
        residual_records.append(rec)
        residual.append({"pid": p.get("pid"), "role": p.get("role"),
                         "status": v["status"], "reason": v["reason"]})
        pgid = p.get("pgid")
        if isinstance(pgid, int) and not isinstance(pgid, bool):
            residual_pgids.add(pgid)
    residual_groups = []
    # Confirm no remaining group descendants even when every recorded leader
    # disappeared; otherwise a hidden child could outlive a reported success.
    for pgid in sorted(recorded_pgids):
        members = _proc_group_members(pgid)
        if members is None:
            residual_groups.append({"pgid": pgid, "members": None,
                                    "unreadable": True})
            if pgid not in residual_pgids:
                rec = {"role": "process_group", "pid": pgid, "pgid": pgid,
                       "boot_id": boot_id(), "process_start_ticks": None,
                       "status": "unknown",
                       "reason": "process group scan unreadable"}
                residual_records.append(rec)
                residual.append({"pid": pgid, "role": "process_group",
                                 "status": "unknown",
                                 "reason": "process group scan unreadable"})
        elif members:
            residual_groups.append({"pgid": pgid, "members": members[:16]})
            if pgid not in residual_pgids:
                rec = {"role": "process_group", "pid": pgid, "pgid": pgid,
                       "boot_id": boot_id(), "process_start_ticks": None,
                       "status": "unknown",
                       "reason": "group descendants remain",
                       "members": members[:16]}
                residual_records.append(rec)
                residual.append({"pid": pgid, "role": "process_group",
                                 "status": "unknown",
                                 "reason": "group descendants remain",
                                 "members": members[:16]})
    return {"stopped": not residual, "residual_processes": residual,
            "residual_records": residual_records,
            "residual_groups": residual_groups, "killed": killed}


def _cleanup_spawned(cfg, procs: list[dict], session_dir: Path,
                     session_id: str, *, display=None) -> dict:
    return stop_runtime(
        cfg, {"state": "running", "display": display, "processes": procs},
        "startup_cleanup", session_dir=session_dir, session_id=session_id,
        display=display)


def _watcher_command(cfg: Config, session_id: str) -> list[str]:
    return [sys.executable, "-m", "aitelier.dev_preview", "_watch", session_id]


def _merge_record_lists(first, second) -> list[dict]:
    out: list[dict] = []
    seen: set = set()
    for item in list(first or []) + list(second or []):
        if not isinstance(item, dict):
            continue
        key = (item.get("role"), item.get("pid"), item.get("pgid"))
        if key in seen:
            continue
        out.append(dict(item))
        seen.add(key)
    return out


def _attach_residual(exc: BaseException, stop_res: dict) -> None:
    extra = getattr(exc, "extra", None)
    if not isinstance(extra, dict):
        extra = {}
        try:
            setattr(exc, "extra", extra)
        except Exception:
            return
    display = stop_res.get("display") if isinstance(stop_res, dict) else None
    if display is not None and not extra.get("display"):
        extra["display"] = display
    if stop_res.get("stopped"):
        if not (extra.get("residual_records") or extra.get("residual_processes")):
            extra.setdefault("cleanup_confirmed", True)
            return
        extra["cleanup_confirmed"] = False
        try:
            setattr(exc, "needs_reconciliation", True)
        except Exception:
            pass
        return
    records = _merge_record_lists(extra.get("residual_records"),
                                  stop_res.get("residual_records"))
    procs = _merge_record_lists(extra.get("residual_processes"),
                                stop_res.get("residual_processes"))
    if not records:
        records = [dict(p) for p in procs]
    if not procs:
        procs = [dict(r) for r in records]
    extra["residual_processes"] = procs
    extra["residual_records"] = records
    extra["cleanup_confirmed"] = False
    try:
        setattr(exc, "needs_reconciliation", True)
    except Exception:
        pass


def _begin_process_record(role: str, proc, pgid: int, tracked: list,
                          *, extra: dict | None = None) -> dict:
    rec = {"role": role, "pid": getattr(proc, "pid", None), "pgid": pgid,
           "boot_id": None, "process_start_ticks": None}
    if extra:
        rec.update(extra)
    tracked.append((proc, rec))
    return rec


def _fill_process_identity(rec: dict) -> None:
    rec["boot_id"] = boot_id()
    info = proc_identity(rec.get("pid"))
    rec["process_start_ticks"] = info["start_ticks"] if info else None


def _residual_record_from_proc(proc, rec: dict | None = None, *,
                               role: str = "process") -> dict:
    out = dict(rec or {})
    if not out.get("role"):
        out["role"] = role
    pid = out.get("pid")
    if pid is None:
        pid = getattr(proc, "pid", None)
        out["pid"] = pid
    if out.get("pgid") is None:
        pgid = None
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
            try:
                pgid = os.getpgid(pid)
            except Exception:
                pgid = None
        out["pgid"] = pgid if pgid is not None else pid
    if not out.get("boot_id"):
        try:
            out["boot_id"] = boot_id()
        except BaseException:
            out["boot_id"] = None
    if not out.get("process_start_ticks") and \
            isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
        try:
            info = proc_identity(pid)
            out["process_start_ticks"] = info["start_ticks"] if info else None
        except BaseException:
            out["process_start_ticks"] = None
    out["status"] = "unknown"
    out["reason"] = "unconfirmed cleanup"
    return out


def _terminate_popen_child(proc) -> bool:
    """Best-effort stop of an interrupted child; True only if confirmed dead."""
    try:
        if proc.poll() is not None:
            return True
    except BaseException:
        pass
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
        try:
            os.killpg(pid, signal.SIGTERM)
        except BaseException:
            pass
    try:
        proc.terminate()
    except BaseException:
        pass
    try:
        proc.wait(timeout=0.5)
        return True
    except BaseException:
        pass
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
        try:
            os.killpg(pid, signal.SIGKILL)
        except BaseException:
            pass
    try:
        proc.kill()
    except BaseException:
        pass
    try:
        proc.wait(timeout=2.0)
        return True
    except BaseException:
        pass
    try:
        return proc.poll() is not None
    except BaseException:
        return False


def _cleanup_interrupted_popen(exc: BaseException, *, tracked: list | None = None,
                               default_role: str = "process") -> list[dict]:
    """Stop interrupted Popen children and return unconfirmed residual records."""
    tracked_map: dict[int, tuple[object, dict]] = {}
    tracked_order: list[int] = []
    for item in tracked or []:
        if not (isinstance(item, (tuple, list)) and len(item) == 2):
            continue
        proc, rec = item
        if id(proc) not in tracked_map:
            tracked_map[id(proc)] = (proc, rec if isinstance(rec, dict) else {})
            tracked_order.append(id(proc))
    role_hints: dict[int, str] = {}
    seen: list[int] = []
    tb = getattr(exc, "__traceback__", None)
    while tb is not None:
        frame = tb.tb_frame
        for name, value in list(frame.f_locals.items()):
            if id(value) in tracked_map or isinstance(value, _SUBPROCESS_POPEN) or (
                    hasattr(value, "poll") and hasattr(value, "wait") and
                    hasattr(value, "pid") and hasattr(value, "kill")):
                if id(value) in tracked_map or isinstance(value, _SUBPROCESS_POPEN) or \
                        type(value).__name__.lower().endswith("popen"):
                    if name in ("watcher", "xvfb", "godot"):
                        role_hints.setdefault(id(value), name)
                    if id(value) not in tracked_map and id(value) not in seen:
                        seen.append(id(value))
        tb = tb.tb_next
    residuals: list[dict] = []
    ordered = tracked_order + [pid for pid in seen if pid not in tracked_map]
    for obj_id in ordered:
        if obj_id in tracked_map:
            proc, rec = tracked_map[obj_id]
        else:
            # Recover the Popen object itself from the scanned traceback frames.
            proc = None
            tb = getattr(exc, "__traceback__", None)
            while tb is not None and proc is None:
                for value in list(tb.tb_frame.f_locals.values()):
                    if id(value) == obj_id:
                        proc = value
                        break
                tb = tb.tb_next
            if proc is None:
                continue
            rec = {"role": role_hints.get(obj_id, default_role),
                   "pid": getattr(proc, "pid", None),
                   "pgid": getattr(proc, "pid", None)}
        if _terminate_popen_child(proc):
            continue
        role = rec.get("role") or role_hints.get(obj_id, default_role)
        residuals.append(_residual_record_from_proc(proc, rec, role=role))
    return residuals

def start_runtime(cfg: Config, session_dir: Path, session_id: str,
                  generation: int, mode: str) -> dict:
    render = ensure_render_backend(cfg)
    source = session_dir / "source"
    if not (source / "project.godot").is_file():
        raise PreviewError("runtime_start_failed", "session source has no project.godot",
                           status="failed", blocked_by="runtime_absent")
    try:
        create_session_layout(session_dir)
        control_dir = session_dir / "tmp" / "control"
        _clean_control_dir(control_dir)
    except PreviewError:
        raise
    except OSError as exc:
        raise PreviewError(
            "runtime_start_failed",
            f"session layout path is not safe: {exc}",
            status="failed", blocked_by="runtime_absent") from exc
    env = private_session_env(cfg, session_dir)
    env["AITELIER_DEV_PREVIEW_CONTROL_DIR"] = str(control_dir)
    env["AITELIER_DEV_PREVIEW_GENERATION"] = str(generation)
    try:
        logs = session_dir / "logs"
        write_private_dir(logs)
    except OSError as exc:
        raise PreviewError(
            "runtime_start_failed",
            f"session logs directory is not safe: {exc}",
            status="failed", blocked_by="runtime_absent") from exc
    procs: list[dict] = []
    tracked: list = []
    display = None
    xvfb = None
    godot = None
    stderr_offset = 0
    gl_device = None
    try:
        if mode == "windowed":
            display = _choose_display(session_id)
            disp_log = None
            try:
                disp_log = _open_log_file(session_dir, "display.log")
                xvfb = subprocess.Popen(
                    [cfg.xvfb_bin, display, "-screen", "0", f"{cfg.resolution}x24",
                     "-nolisten", "tcp"],
                    stdin=subprocess.DEVNULL, stdout=disp_log,
                    stderr=subprocess.STDOUT, process_group=0, close_fds=True,
                    env=env)
            except OSError as exc:
                raise PreviewError("runtime_start_failed",
                                   "Xvfb display helper is not available",
                                   status="failed", blocked_by="runtime_absent") from exc
            finally:
                if disp_log is not None:
                    try:
                        disp_log.close()
                    except OSError:
                        pass
            xvfb_rec = _begin_process_record(
                "xvfb", xvfb, xvfb.pid, tracked, extra={"display": display})
            procs.append(xvfb_rec)
            _fill_process_identity(xvfb_rec)
            recorded = _record_process("xvfb", xvfb, xvfb.pid)
            xvfb_rec.update({k: recorded.get(k) for k in
                             ("role", "pid", "pgid", "boot_id",
                              "process_start_ticks")})
            xvfb_rec["display"] = display
            n = display.lstrip(":")
            deadline = time.monotonic() + cfg.display_ready_sec
            ready_display = False
            while time.monotonic() < deadline:
                if xvfb.poll() is not None:
                    raise PreviewError("runtime_start_failed",
                                       "Xvfb display helper exited during startup",
                                       status="failed", blocked_by="runtime_absent")
                if Path(f"/tmp/.X11-unix/X{n}").exists():
                    ready_display = True
                    break
                time.sleep(0.02)
            if not ready_display:
                raise PreviewError("runtime_start_failed",
                                   "Xvfb display did not become ready",
                                   status="failed", blocked_by="runtime_absent")
            if verify_process_record(xvfb_rec, cfg, session_dir, session_id,
                                     display=display)["status"] != "live":
                raise PreviewError("runtime_start_failed",
                                   "Xvfb process identity could not be verified",
                                   status="failed", blocked_by="runtime_absent")
            env["DISPLAY"] = display
        else:
            env.pop("DISPLAY", None)
        pgid = xvfb.pid if xvfb is not None else 0
        if mode == "windowed":
            cmd = [cfg.godot_bin, "--path", str(source),
                   "--display-driver", "x11", "--rendering-driver", "opengl3",
                   "--resolution", cfg.resolution]
        else:
            cmd = [cfg.godot_bin, "--headless", "--path", str(source),
                   "--resolution", cfg.resolution]
        stderr_path = logs / "stderr.log"
        try:
            st_stderr = os.lstat(stderr_path)
            stderr_offset = st_stderr.st_size if stat.S_ISREG(st_stderr.st_mode) else 0
        except OSError:
            stderr_offset = 0
        out_log = None
        err_log = None
        try:
            out_log = _open_log_file(session_dir, "stdout.log")
            err_log = _open_log_file(session_dir, "stderr.log")
            try:
                godot = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=out_log, stderr=err_log,
                    process_group=pgid if pgid else 0, close_fds=True, env=env)
            except OSError as exc:
                raise PreviewError("runtime_start_failed", "GODOT_BIN is not available",
                                   status="failed", blocked_by="runtime_absent") from exc
        except OSError as exc:
            raise PreviewError("runtime_start_failed",
                               f"runtime log unavailable: {exc}",
                               status="failed", blocked_by="runtime_absent") from exc
        finally:
            if out_log is not None:
                try:
                    out_log.close()
                except OSError:
                    pass
            if err_log is not None:
                try:
                    err_log.close()
                except OSError:
                    pass
        actual_pgid = pgid if pgid else godot.pid
        godot_rec = _begin_process_record("godot", godot, actual_pgid, tracked)
        procs.append(godot_rec)
        _fill_process_identity(godot_rec)
        recorded = _record_process("godot", godot, actual_pgid)
        godot_rec.update({k: recorded.get(k) for k in
                          ("role", "pid", "pgid", "boot_id",
                           "process_start_ticks")})
        ready_path = control_dir / "ready.json"
        deadline = time.monotonic() + cfg.start_wait_sec
        ready = False
        while time.monotonic() < deadline:
            if godot.poll() is not None:
                break
            if ready_path.is_file():
                try:
                    ready_data = json.loads(ready_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    ready_data = None
                if isinstance(ready_data, dict):
                    rpid = ready_data.get("pid")
                    rgen = ready_data.get("generation")
                    if not isinstance(rpid, int) or isinstance(rpid, bool) or \
                            rpid != godot.pid:
                        raise PreviewError(
                            "runtime_start_failed",
                            "runtime readiness pid mismatch",
                            status="failed", blocked_by="runtime_absent")
                    if not isinstance(rgen, int) or isinstance(rgen, bool) or \
                            rgen != generation:
                        raise PreviewError(
                            "runtime_start_failed",
                            "runtime readiness generation mismatch",
                            status="failed", blocked_by="runtime_absent")
                    ready = True
                    break
            time.sleep(0.02)
        if not ready:
            tail = ""
            try:
                st = os.lstat(stderr_path)
                if stat.S_ISREG(st.st_mode):
                    tail = bounded_text(
                        stderr_path.read_text(encoding="utf-8", errors="replace"), 512)
            except OSError:
                pass
            raise PreviewError("runtime_start_failed",
                               "runtime did not become ready: " + (tail or "no ready signal"),
                               status="failed", blocked_by="runtime_absent")
        if verify_process_record(godot_rec, cfg, session_dir, session_id,
                                 display=display)["status"] != "live":
            raise PreviewError("runtime_start_failed",
                               "runtime process identity could not be verified",
                               status="failed", blocked_by="runtime_absent")
        if xvfb is not None and verify_process_record(
                procs[0], cfg, session_dir, session_id,
                display=display)["status"] != "live":
            raise PreviewError("runtime_start_failed",
                               "Xvfb process exited during engine startup",
                               status="failed", blocked_by="runtime_absent")
        try:
            st_stderr = os.lstat(stderr_path)
            if stat.S_ISREG(st_stderr.st_mode):
                with stderr_path.open("rb") as fh:
                    if stderr_offset > st_stderr.st_size:
                        stderr_offset = 0
                    fh.seek(stderr_offset)
                    current_stderr = fh.read().decode("utf-8", "replace")
                matches = _GL_DEVICE_RE.findall(current_stderr)
                if matches:
                    gl_device = matches[-1].strip()[:80]
        except OSError:
            pass
        godot_proc = next(p for p in procs if p["role"] == "godot")
        return {
            "state": "running",
            "pid": godot_proc["pid"],
            "pgid": godot_proc["pgid"],
            "started_utc": utc_iso(None),
            "generation": generation,
            "mode": mode,
            "display": display,
            "render_backend": render["render_backend"],
            "render_gl_device": gl_device,
            "processes": procs,
            "control_dir": str(control_dir),
        }
    except BaseException as exc:
        interrupted_residuals: list[dict] = []
        try:
            interrupted_residuals = _cleanup_interrupted_popen(
                exc, tracked=tracked, default_role="godot")
        except BaseException:
            pass
        cleanup = _cleanup_spawned(cfg, procs, session_dir, session_id,
                                   display=display)
        if interrupted_residuals:
            merged_records = _merge_record_lists(
                cleanup.get("residual_records"), interrupted_residuals)
            merged_procs = _merge_record_lists(
                cleanup.get("residual_processes"), interrupted_residuals)
            cleanup.update({
                "stopped": False,
                "residual_records": merged_records,
                "residual_processes": merged_procs,
            })
        cleanup["display"] = display
        _attach_residual(exc, cleanup)
        if isinstance(exc, PreviewError):
            raise
        if isinstance(exc, Exception):
            wrapped = PreviewError(
                "runtime_start_failed", f"runtime start failed: {exc}",
                status="failed", blocked_by="runtime_absent")
            _attach_residual(wrapped, cleanup)
            raise wrapped from exc
        raise

def start_watcher(cfg: Config, session_dir: Path, session_id: str) -> dict:
    """Start the per-session resident formal-demand watcher (own process group).

    Minimal allowlisted env + verified identity + one-session watcher token;
    no render slot/GPU/formal lock. Caller records/authorizes it in session state.
    """
    session_dir = _canonical_path(session_dir)

    def _abs_str(value) -> str:
        return str(_path_with_physical_parent(value))

    def _canon_str(value) -> str:
        return str(_canonical_path(value))

    logs = session_dir / "logs"
    write_private_dir(logs)
    token = secrets.token_hex(16)
    render_effect_lock = getattr(cfg, "render_effect_lock", None)
    if render_effect_lock is None:
        try:
            render_effect_lock = Path(cfg.formal_owners_db).with_name(
                "render-effect.lock")
        except ValueError:
            render_effect_lock = None
    owners_abs = _abs_str(cfg.formal_owners_db)
    deploy_abs = _abs_str(cfg.deployment_lock)
    state_abs = _abs_str(cfg.state_root)
    render_abs = _abs_str(render_effect_lock) if render_effect_lock is not None else None
    home_abs = str(session_dir / "home")
    tmp_abs = str(session_dir / "tmp")
    godot_bin = str(cfg.godot_bin)
    if os.path.isabs(godot_bin) or "/" in godot_bin or os.sep in godot_bin:
        godot_bin = _canon_str(godot_bin)
    xvfb_bin = str(cfg.xvfb_bin)
    if os.path.isabs(xvfb_bin) or "/" in xvfb_bin or os.sep in xvfb_bin:
        xvfb_bin = _canon_str(xvfb_bin)
    registration_deadline = time.monotonic() + float(cfg.start_wait_sec)
    if not math.isfinite(registration_deadline):
        raise PreviewError(
            "runtime_start_failed",
            "watcher registration deadline is not finite",
            status="failed", blocked_by="runtime_absent")
    reg_rfd = None
    reg_wfd = None
    wlog = None
    watcher = None
    watcher_rec = None
    tracked: list = []
    try:
        try:
            reg_rfd, reg_wfd = os.pipe()
            os.set_inheritable(reg_wfd, True)
        except OSError as exc:
            raise PreviewError(
                "runtime_start_failed",
                f"watcher registration channel unavailable: {exc}",
                status="failed", blocked_by="runtime_absent") from exc
        wenv = minimal_base_env()
        wenv.update({
            "AITELIER_DEV_PREVIEW_OWNER": cfg.owner,
            "AITELIER_DEV_PREVIEW_WORKER_ID": cfg.worker_id,
            "AITELIER_DEV_PREVIEW_PROJECT": cfg.project_id,
            "AITELIER_DEV_PREVIEW_ATTEMPT": cfg.attempt_id,
            "AITELIER_DEV_PREVIEW_WATCH_TOKEN": token,
            "AITELIER_DEV_PREVIEW_STATE_ROOT": state_abs,
            "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB": owners_abs,
            "GODOT_LIFECYCLE_DB": owners_abs,
            "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK": deploy_abs,
            "GODOT_DEPLOYMENT_LOCK": deploy_abs,
            "AITELIER_DEV_PREVIEW_FORMAL_POLL_SEC": str(cfg.formal_poll_sec),
            "AITELIER_DEV_PREVIEW_STOP_WAIT_SEC": str(cfg.stop_wait_sec),
            "AITELIER_DEV_PREVIEW_START_WAIT_SEC": str(cfg.start_wait_sec),
            "AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE": str(registration_deadline),
            "AITELIER_DEV_PREVIEW_REGISTRATION_FD": str(reg_wfd),
            "AITELIER_PREVIEW_SLOTS": str(cfg.slots),
            "AITELIER_PREVIEW_LEASE_SEC": str(cfg.lease_sec),
            "AITELIER_PREVIEW_HEARTBEAT_SEC": str(cfg.heartbeat_sec),
            "GODOT_BIN": godot_bin,
            "AITELIER_DEV_PREVIEW_XVFB_BIN": xvfb_bin,
            "PYTHONPATH": str(REPO_ROOT),
            "HOME": home_abs,
            "TMPDIR": tmp_abs,
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        if render_abs is not None:
            wenv["GODOT_RENDER_EFFECT_LOCK"] = render_abs
        if getattr(cfg, "export_templates_dir", None):
            wenv["AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR"] = _abs_str(
                cfg.export_templates_dir)
        if getattr(cfg, "authorized_roots", None):
            wenv["AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS"] = "\n".join(
                _canon_str(root) for root in cfg.authorized_roots)
        try:
            wlog = _open_log_file(session_dir, "watcher.log")
        except OSError as exc:
            raise PreviewError("runtime_start_failed",
                               f"watcher log unavailable: {exc}",
                               status="failed", blocked_by="runtime_absent") from exc
        try:
            try:
                watcher = subprocess.Popen(
                    _watcher_command(cfg, session_id), stdin=subprocess.DEVNULL,
                    stdout=wlog, stderr=subprocess.STDOUT, process_group=0,
                    close_fds=True, pass_fds=(reg_wfd,), env=wenv, cwd=tmp_abs)
                watcher_rec = _begin_process_record(
                    "watcher", watcher, watcher.pid, tracked)
                _fill_process_identity(watcher_rec)
            except OSError as exc:
                raise PreviewError("runtime_start_failed",
                                   f"watcher could not start: {exc}",
                                   status="failed", blocked_by="runtime_absent") from exc
        finally:
            if wlog is not None:
                wlog.close()
                wlog = None
        os.close(reg_wfd)
        reg_wfd = None
        recorded = _record_process("watcher", watcher, watcher.pid)
        watcher_rec.update({k: recorded.get(k) for k in
                            ("role", "pid", "pgid", "boot_id",
                             "process_start_ticks")})
        watcher_rec["watcher_token"] = token
        watcher_rec["_registration_deadline"] = registration_deadline
        watcher_rec["_registration_fd"] = reg_rfd
        reg_rfd = None
        return watcher_rec
    except BaseException as exc:
        residual_records: list[dict] = []
        try:
            residual_records = _cleanup_interrupted_popen(
                exc, tracked=tracked, default_role="watcher")
        except BaseException:
            pass
        if residual_records:
            _attach_residual(exc, {
                "stopped": False,
                "residual_processes": residual_records,
                "residual_records": residual_records,
            })
        raise
    finally:
        if wlog is not None:
            try:
                wlog.close()
            except OSError:
                pass
        if reg_wfd is not None:
            try:
                os.close(reg_wfd)
            except OSError:
                pass
        if reg_rfd is not None:
            try:
                os.close(reg_rfd)
            except OSError:
                pass

def runtime_alive(runtime: dict | None, cfg=None, session_dir: Path | None = None,
                  session_id: str | None = None) -> bool:
    if not isinstance(runtime, dict) or runtime.get("state") != "running":
        return False
    procs = runtime.get("processes") or []
    godot = next((p for p in procs if isinstance(p, dict) and p.get("role") == "godot"), None)
    if godot is None:
        return False
    return verify_process_record(
        godot, cfg, session_dir, session_id,
        display=runtime.get("display"))["status"] == "live"


def watcher_alive(runtime: dict | None, cfg=None, session_dir: Path | None = None,
                  session_id: str | None = None) -> bool:
    if not isinstance(runtime, dict):
        return False
    procs = runtime.get("processes") or []
    watcher = next((p for p in procs if isinstance(p, dict) and p.get("role") == "watcher"), None)
    return watcher is not None and verify_process_record(
        watcher, cfg, session_dir, session_id,
        display=runtime.get("display"))["status"] == "live"


def stop_runtime(cfg: Config, runtime: dict | None, reason: str = "stopped", *,
                 session_dir: Path | None = None,
                 session_id: str | None = None,
                 display: str | None = None) -> dict:
    """Stop only independently-verified own processes; confirm group emptiness."""
    if not isinstance(runtime, dict):
        return {"stopped": True, "residual_processes": [], "residual_records": [],
                "residual_groups": [], "killed": False}
    procs = [p for p in (runtime.get("processes") or []) if isinstance(p, dict)]
    if not procs and runtime.get("pid"):
        procs = [{"role": "godot", "pid": runtime.get("pid"),
                  "pgid": runtime.get("pgid"),
                  "boot_id": runtime.get("boot_id"),
                  "process_start_ticks": runtime.get("process_start_ticks")}]
    if not procs:
        procs = [p for p in (runtime.get("residual_records") or [])
                 if isinstance(p, dict)]
    if display is None:
        display = runtime.get("display")
    extra_pgids = []
    if not procs and isinstance(runtime.get("pgid"), int):
        extra_pgids.append(runtime.get("pgid"))
    if not procs and not extra_pgids:
        if runtime.get("residual_unconfirmed") or runtime.get("residual_processes"):
            recs = [p for p in (runtime.get("residual_records") or [])
                    if isinstance(p, dict)]
            procs = recs
            if not procs:
                return {"stopped": False,
                        "residual_processes": runtime.get("residual_processes") or [],
                        "residual_records": [],
                        "residual_groups": [], "killed": False}
        else:
            return {"stopped": True, "residual_processes": [],
                    "residual_records": [], "residual_groups": [], "killed": False}
    return _stop_records(cfg, procs, session_dir, session_id, reason,
                         display=display, extra_pgids=extra_pgids)


def apply_stop_result(runtime: dict | None, stop_res: dict, reason: str,
                      desired_state: str) -> dict:
    """Update a runtime record truthfully; preserve unconfirmed residual records."""
    rt = dict(runtime or {})
    if stop_res.get("stopped"):
        rt.update({"state": desired_state, "pid": None, "pgid": None,
                   "processes": [], "residual_processes": [],
                   "residual_records": [], "residual_unconfirmed": False,
                   "last_stop_ok": True})
        if desired_state == "parked":
            rt["parked_reason"] = reason
            rt["parked_utc"] = utc_iso(None)
        else:
            rt["stopped_reason"] = reason
            rt["stopped_utc"] = utc_iso(None)
    else:
        keep_pids = {x.get("pid") for x in stop_res.get("residual_processes") or []}
        kept = []
        seen = set()
        for p in (rt.get("processes") or []):
            if isinstance(p, dict) and p.get("pid") in keep_pids:
                key = (p.get("role"), p.get("pid"), p.get("pgid"))
                if key not in seen:
                    kept.append(p)
                    seen.add(key)
        for rec in (stop_res.get("residual_records") or []):
            if isinstance(rec, dict):
                key = (rec.get("role"), rec.get("pid"), rec.get("pgid"))
                if key not in seen:
                    kept.append(rec)
                    seen.add(key)
        rt.update({"state": "failed", "processes": kept,
                   "residual_processes": stop_res.get("residual_processes") or [],
                   "residual_records": kept,
                   "residual_unconfirmed": True,
                   "failed_reason": "residual_processes",
                   "residual_reason": reason, "last_stop_ok": False})
    return rt


def has_residual_records(runtime: dict | None) -> bool:
    if not isinstance(runtime, dict):
        return False
    if runtime.get("residual_unconfirmed") or runtime.get("residual_processes") or \
            runtime.get("residual_records"):
        return True
    if runtime.get("state") in ("failed", "residual") and runtime.get("processes"):
        return True
    return False


# ── request/reply protocol ──────────────────────────────────────────────────
class RequestCancelled(Exception):
    pass


def parse_png_size_bytes(data: bytes) -> tuple[int, int] | None:
    """Validate full PNG structure/CRC/IDAT/IEND (and zlib row size)."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33:
        return None
    if len(data) > 64 * 1024 * 1024:
        return None
    if bytes(data[:8]) != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = None
    bit_depth = color_type = interlace = None
    idat = bytearray()
    seen_ihdr = seen_idat = seen_iend = seen_plte = False
    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    allowed_bits = {0: (1, 2, 4, 8, 16), 2: (8, 16),
                    3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    total = len(data)
    while pos + 8 <= total:
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = bytes(data[pos + 4:pos + 8])
        pos += 8
        if length > 64 * 1024 * 1024 or pos + length + 4 > total:
            return None
        chunk = data[pos:pos + length]
        crc_stored = struct.unpack(">I", data[pos + length:pos + length + 4])[0]
        pos += length + 4
        if (zlib.crc32(typ + bytes(chunk)) & 0xffffffff) != crc_stored:
            return None
        if not seen_ihdr:
            if typ != b"IHDR" or length != 13:
                return None
            width, height, bit_depth, color_type, comp, flt, interlace = \
                struct.unpack(">IIBBBBB", chunk)
            if width <= 0 or height <= 0 or width > 16384 or height > 16384:
                return None
            if comp != 0 or flt != 0 or interlace != 0:
                return None
            if color_type not in allowed_bits or \
                    bit_depth not in allowed_bits[color_type]:
                return None
            seen_ihdr = True
        elif typ == b"IHDR":
            return None
        elif typ == b"PLTE":
            if not seen_ihdr or seen_idat or seen_plte:
                return None
            if color_type not in (2, 3, 6):
                return None
            if length == 0 or length % 3 != 0 or length > 768:
                return None
            if color_type == 3 and (length // 3) > (1 << bit_depth):
                return None
            seen_plte = True
        elif typ == b"IDAT":
            if not seen_ihdr:
                return None
            seen_idat = True
            idat.extend(chunk)
        elif typ == b"IEND":
            if length != 0:
                return None
            seen_iend = True
            if pos != total:
                return None
            break
        pos_after = pos
    if not (seen_ihdr and seen_idat and seen_iend and idat):
        return None
    if color_type == 3 and not seen_plte:
        return None
    channels = channels_map[color_type]
    bits_per_pixel = channels * bit_depth
    stride = (int(width) * bits_per_pixel + 7) // 8
    expected = int(height) * (stride + 1)
    if expected <= 0 or expected > 64 * 1024 * 1024:
        return None
    try:
        dec = zlib.decompressobj()
        # Bound inflation at expected+1 bytes; a compression bomb cannot expand
        # arbitrarily in memory and is rejected as soon as output exceeds the
        # exact image payload size.
        raw = dec.decompress(bytes(idat), expected + 1)
        if len(raw) > expected:
            return None
        if dec.unconsumed_tail:
            extra = dec.decompress(dec.unconsumed_tail, 1)
            if extra:
                return None
            if dec.unconsumed_tail:
                return None
        if not dec.eof:
            return None
    except zlib.error:
        return None
    if len(raw) != expected:
        return None
    row_len = stride + 1
    for off in range(0, expected, row_len):
        if raw[off] not in (0, 1, 2, 3, 4):
            return None
    return int(width), int(height)


def parse_png_size(path: Path) -> tuple[int, int] | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return parse_png_size_bytes(data)


def make_request(cfg: Config, session_dir: Path, session_id: str,
                 runtime: dict, generation: int,
                 runtime_actions: list[dict], cancel, formal_check) -> tuple[dict, str]:
    """Send one declarative action batch to the session's own runtime."""
    if cancel is not None and cancel.is_set():
        raise RequestCancelled()
    control = session_dir / "tmp" / "control"
    write_private_dir(control)
    req_id = uuid.uuid4().hex[:16]
    request = {"id": req_id, "generation": generation,
               "pid": runtime.get("pid"), "actions": runtime_actions}
    req_path = control / f"{req_id}.request.json"
    if cancel is not None and cancel.is_set():
        raise RequestCancelled()
    write_private_file(req_path, json_bytes(request))
    reply_path = control / f"{req_id}.reply.json"
    started = time.monotonic()
    deadline = started + cfg.action_timeout_sec
    last_formal = 0.0
    last_alive = 0.0
    try:
        while True:
            if cancel is not None and cancel.is_set():
                raise RequestCancelled()
            now = time.monotonic()
            if formal_check is not None and now - last_formal >= cfg.formal_poll_sec:
                last_formal = now
                formal = formal_check()
                if formal.get("formal_demand"):
                    raise FormalPark(formal, waited_sec=now - started,
                                     wait_timeout_sec=cfg.action_timeout_sec)
            if reply_path.is_file():
                try:
                    reply = json.loads(reply_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    reply = None
                if isinstance(reply, dict):
                    return reply, req_id
            if now - last_alive >= 0.2:
                last_alive = now
                if not runtime_alive(runtime, cfg, session_dir, session_id):
                    raise PreviewError("runtime_absent",
                                       "runtime process exited during action",
                                       status="failed", blocked_by="runtime_absent")
            if now >= deadline:
                raise PreviewError(
                    "action_timeout",
                    f"preview action timed out after {cfg.action_timeout_sec}s",
                    status="failed", blocked_by="runtime_absent")
            time.sleep(0.02)
    finally:
        for p in (req_path, reply_path):
            _safe_unlink(p)
