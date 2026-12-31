"""Engine runtime, check/cache, private display/process group and observation."""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import (CACHE_FORMAT_VERSION, PROBE_AUTOLOAD_LINE, PROBE_FILENAME)
from .config import Config, PreviewError
from .envelope import (bounded_text, json_bytes, sha256_bytes, sha256_file, utc_iso,
                       write_private_dir, write_private_file)
from .slots import FormalPark, boot_id, proc_identity, recorded_process_status
from .source import Manifest, stage_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]

_GL_DEVICE_RE = re.compile(r"Using Device:\s*(.+)")
_SCRIPT_ERR = re.compile(r"^SCRIPT ERROR:\s*(.*)")
_USER_ERR = re.compile(r"^(?:USER )?ERROR:\s*(.*)")
_FAILED_LOAD = re.compile(r'^ERROR: Failed to load script "(res://[^"]+)"')
_AT = re.compile(r"^\s*at:\s*(.*?)\s*\((.+?):(\d+)\)")

_COMPILE_PHASES = ("cold_import", "warm_import", "explicit_reparse")

# Explicit re-parse over every parent .gd on a bare SceneTree (mirrored from
# docker/godot/godot_harness.py:_PARSE_ALL_GD; parse errors only gate).
_PARSE_ALL_GD = """extends SceneTree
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
\t\telif n.ends_with(".gd"):
\t\t\tout.append(dir_path.path_join(n))
\t\tn = d.get_next()
\td.list_dir_end()

func _init() -> void:
\tvar files: Array = []
\t_walk("res://", files)
\tvar loaded := 0
\tfor f in files:
\t\tif f.ends_with("__parse_all.gd"):
\t\t\tcontinue
\t\tvar r = ResourceLoader.load(f)
\t\tif r == null:
\t\t\tpush_error("Failed to load script \\"%s\\"" % f)
\t\telse:
\t\t\tloaded += 1
\tprint("PARSE_ALL_LOADED=%d/%d" % [loaded, files.size() - 1])
\tquit()
"""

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


def create_session_layout(session_dir: Path) -> None:
    for sub in ("source", "home", "xdg/data", "xdg/config", "xdg/cache",
                "tmp", "logs", "evidence", "cache", "tmp/control"):
        write_private_dir(session_dir / sub)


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
    text = pg.read_text(encoding="utf-8", errors="replace")
    if PROBE_AUTOLOAD_LINE in text:
        return
    if "[autoload]" in text:
        text = text.replace("[autoload]", "[autoload]\n" + PROBE_AUTOLOAD_LINE, 1)
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "\n[autoload]\n" + PROBE_AUTOLOAD_LINE + "\n"
    write_private_file(pg, text.encode("utf-8"))


def strip_probe_text(text: str) -> str:
    if PROBE_AUTOLOAD_LINE not in text:
        return text
    lines = [ln for ln in text.splitlines() if ln.strip() != PROBE_AUTOLOAD_LINE]
    out = "\n".join(lines)
    if text.endswith("\n"):
        out += "\n"
    return out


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
        pg.write_text(strip_probe_text(pg.read_text(encoding="utf-8", errors="replace")),
                      encoding="utf-8")
    return stage, dst


# ── compile / import / web export ───────────────────────────────────────────
def _run_engine(cfg: Config, args: list[str], env: dict, timeout: float,
                cwd: Path | None = None) -> subprocess.CompletedProcess:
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


def _import_timeout() -> float:
    return float(os.environ.get("AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC", "120"))


def _dedupe_errors(errors: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in errors:
        key = (e.get("kind"), e.get("file"), e.get("line"), e.get("msg"))
        if key not in seen:
            seen.add(key)
            out.append(e)
    out.sort(key=lambda e: (e.get("kind") != "parse", str(e.get("file") or "")))
    return out


def compile_staged(cfg: Config, stage_dir: Path, proj_root: Path,
                   timeout: float | None = None) -> dict:
    """Cold diagnostic import + authoritative warm import + explicit reparse.

    Mirrors godot_harness.compile_project: the cold import is diagnostic only
    and never gates; warm import parse/load errors and explicit ``--script``
    parse errors (load failures ignored) gate; deduped, res:// file+line kept.
    """
    timeout = timeout or _import_timeout()
    home = stage_dir / "home"
    env = private_session_env(cfg, stage_dir)
    env.update(_private_home_env(home))
    env.pop("DISPLAY", None)
    cold = _run_engine(cfg, ["--headless", "--path", str(proj_root), "--import"],
                       env, timeout)
    warm = _run_engine(cfg, ["--headless", "--path", str(proj_root), "--import"],
                       env, timeout)
    probe = proj_root / "__parse_all.gd"
    probe.write_text(_PARSE_ALL_GD, encoding="utf-8")
    try:
        reparse = _run_engine(
            cfg, ["--headless", "--path", str(proj_root), "--script",
                  "res://__parse_all.gd"], env, timeout)
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    warm_err = (warm.stderr or b"").decode("utf-8", "replace")
    cold_err = (cold.stderr or b"").decode("utf-8", "replace")
    reparse_err = (reparse.stderr or b"").decode("utf-8", "replace")
    reparse_out = (reparse.stdout or b"").decode("utf-8", "replace")
    errors = [e for e in parse_errors(warm_err) if e.get("kind") in ("parse", "load")]
    if not errors and warm.returncode != 0:
        errors = [{"kind": "engine", "file": None, "line": None,
                   "msg": f"godot --import exited {warm.returncode}"}]
    errors += [e for e in parse_errors(reparse_err) if e.get("kind") == "parse"]
    errors = _dedupe_errors(errors)
    passed = not errors and warm.returncode == 0
    loaded_ok = -1
    for line in reparse_out.splitlines():
        if line.startswith("PARSE_ALL_LOADED="):
            try:
                loaded_ok = int(line.split("=", 1)[1].split("/")[0])
            except (ValueError, IndexError):
                loaded_ok = -1
    return {
        "compile_ok": passed,
        "errors": errors[:32],
        "returncode": warm.returncode,
        "phases": {
            "cold_import": {"returncode": cold.returncode,
                            "diagnostic_errors_ignored":
                                len([e for e in parse_errors(cold_err)
                                     if e.get("kind") in ("parse", "load")])},
            "warm_import": {"returncode": warm.returncode},
            "explicit_reparse": {"returncode": reparse.returncode,
                                 "scripts_loaded": loaded_ok},
        },
        "stderr_tail": bounded_text(warm_err, 1024),
        "stdout_tail": bounded_text((warm.stdout or b"").decode("utf-8", "replace"), 512),
    }


def import_session(cfg: Config, session_dir: Path, generation: int,
                   timeout: float | None = None) -> dict:
    timeout = timeout or _import_timeout()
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
    timeout = timeout or _import_timeout()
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


def _seal_cache_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
        here = Path(dirpath)
        for name in filenames:
            try:
                os.chmod(here / name, 0o444)
            except OSError:
                pass
        try:
            os.chmod(here, 0o555)
        except OSError:
            pass


def _unseal_and_remove(root: Path) -> None:
    if not root.exists() and not root.is_symlink():
        return
    if root.is_symlink():
        try:
            root.unlink()
        except OSError:
            pass
        return
    for dirpath, _dirnames, filenames in os.walk(root, topdown=True):
        here = Path(dirpath)
        try:
            os.chmod(here, 0o700)
        except OSError:
            pass
        for name in filenames:
            try:
                os.chmod(here / name, 0o600)
            except OSError:
                pass
    shutil.rmtree(root, ignore_errors=True)


def _copy_cache_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        _unseal_and_remove(dst)
    if src.is_dir():
        shutil.copytree(src, dst)
        for dirpath, _dirnames, filenames in os.walk(dst):
            here = Path(dirpath)
            try:
                os.chmod(here, 0o700)
            except OSError:
                pass
            for name in filenames:
                p = here / name
                try:
                    mode = 0o700 if (os.lstat(p).st_mode & 0o111) else 0o600
                    os.chmod(p, mode)
                except OSError:
                    pass
    else:
        dst.mkdir(parents=True, mode=0o700)


def populate_cache_tree(cache_dir: Path, tree_root: Path, identity: dict) -> None:
    """Build a sealed cache entry (godot_cache + identity.json) in `cache_dir`."""
    if cache_dir.exists():
        _unseal_and_remove(cache_dir)
    write_private_dir(cache_dir)
    entry = cache_dir / "godot_cache"
    src = tree_root / ".godot"
    if src.is_dir():
        shutil.copytree(src, entry, symlinks=False,
                        ignore=shutil.ignore_patterns("*.tmp"))
    else:
        entry.mkdir(parents=True, mode=0o700)
    _seal_cache_tree(entry)
    write_private_file(cache_dir / "identity.json",
                       json.dumps(identity, sort_keys=True).encode("utf-8"))


def populate_cache(cfg: Config, session_dir: Path, identity: dict) -> None:
    cache_root = session_dir / "cache"
    write_private_dir(cache_root)
    entry = cache_root / "godot_cache"
    if entry.exists():
        _unseal_and_remove(entry)
    src = session_dir / "source" / ".godot"
    if src.is_dir():
        shutil.copytree(src, entry, symlinks=False,
                        ignore=shutil.ignore_patterns("*.tmp"))
    else:
        entry.mkdir(parents=True, mode=0o700)
    _seal_cache_tree(entry)
    write_private_file(cache_root / "identity.json",
                       json.dumps(identity, sort_keys=True).encode("utf-8"))


def read_cache_identity(session_dir: Path) -> dict | None:
    ident_path = session_dir / "cache" / "identity.json"
    if not ident_path.is_file():
        return None
    try:
        data = json.loads(ident_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def resolve_session_cache(cfg: Config, session_dir: Path, manifest: Manifest,
                          *, reuse_requested: bool) -> dict:
    """Reuse only under exact cache identity; mismatches replace + fresh import."""
    target = cache_identity(cfg, manifest.project_config_sha256)
    cache_root = session_dir / "cache"
    prev = read_cache_identity(session_dir)
    prev_key = prev.get("cache_key") if isinstance(prev, dict) else None
    entry = cache_root / "godot_cache"
    if prev_key and prev_key == target["cache_key"] and entry.is_dir():
        _copy_cache_tree(entry, session_dir / "source" / ".godot")
        return {"cache_key": target["cache_key"], "reused": True,
                "fresh_import": False, "import_ran": False,
                "requested_reuse": bool(reuse_requested),
                "identity_mismatch": False, "code": None,
                "engine_version": target["engine_version"],
                "engine_digest": target["engine_digest"],
                "project_config_sha256": target["project_config_sha256"],
                "cache_format": target["cache_format"]}
    mismatch = bool(reuse_requested and prev_key is not None and
                    prev_key != target["cache_key"])
    if (session_dir / "source" / ".godot").exists():
        shutil.rmtree(session_dir / "source" / ".godot", ignore_errors=True)
    for p in (cache_root / "godot_cache", cache_root / "identity.json"):
        if p.is_dir():
            _unseal_and_remove(p)
        elif p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    import_session(cfg, session_dir, 0)
    populate_cache(cfg, session_dir, target)
    return {"cache_key": target["cache_key"], "reused": False,
            "fresh_import": True, "import_ran": True,
            "requested_reuse": bool(reuse_requested),
            "identity_mismatch": mismatch,
            "code": "cache_identity_mismatch" if mismatch else None,
            "previous_cache_key": prev_key,
            "engine_version": target["engine_version"],
            "engine_digest": target["engine_digest"],
            "project_config_sha256": target["project_config_sha256"],
            "cache_format": target["cache_format"]}


def prepare_candidate_cache(cfg: Config, session_dir: Path, manifest: Manifest,
                            run_tree_root: Path, stage_dir: Path,
                            cache_new_dir: Path, *, reuse_requested: bool) -> dict:
    """Resolve + refresh the cache for a staged candidate tree.

    Never mutates committed session source/cache: the sealed new cache entry
    is built in `cache_new_dir`, and import always runs on the candidate tree
    after a manifest change so changed imported assets are refreshed even when
    project.godot/engine identity is unchanged.
    """
    target = cache_identity(cfg, manifest.project_config_sha256)
    prev = read_cache_identity(session_dir)
    prev_key = prev.get("cache_key") if isinstance(prev, dict) else None
    old_entry = session_dir / "cache" / "godot_cache"
    reuse = bool(prev_key and prev_key == target["cache_key"] and old_entry.is_dir())
    if reuse:
        _copy_cache_tree(old_entry, run_tree_root / ".godot")
    elif (run_tree_root / ".godot").exists():
        shutil.rmtree(run_tree_root / ".godot", ignore_errors=True)
    import_tree(cfg, run_tree_root, stage_dir, stage_dir / "home")
    populate_cache_tree(cache_new_dir, run_tree_root, target)
    mismatch = bool(reuse_requested and prev_key is not None and
                    prev_key != target["cache_key"])
    return {"cache_key": target["cache_key"], "reused": reuse,
            "fresh_import": not reuse, "import_ran": True,
            "requested_reuse": bool(reuse_requested),
            "identity_mismatch": mismatch,
            "code": "cache_identity_mismatch" if mismatch else None,
            "previous_cache_key": prev_key,
            "engine_version": target["engine_version"],
            "engine_digest": target["engine_digest"],
            "project_config_sha256": target["project_config_sha256"],
            "cache_format": target["cache_format"]}


def prepare_web_templates(cfg: Config, home: Path) -> str | None:
    """Expose installed read-only Web export templates inside private HOME."""
    source = Path(cfg.export_templates_dir) if cfg.export_templates_dir else None
    if source is None or not source.is_dir():
        return None
    target = home / ".local" / "share" / "godot" / "export_templates"
    write_private_dir(target.parent)
    if target.is_symlink() or target.exists():
        return str(target)
    try:
        os.symlink(str(source), str(target))
    except OSError:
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


def run_web_export(cfg: Config, session_dir: Path, proj_root: Path,
                   stage_home: Path, *, cancel=None, formal_check=None) -> dict:
    out_dir = session_dir / "evidence" / "web"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    write_private_dir(out_dir)
    templates = prepare_web_templates(cfg, stage_home)
    env = private_session_env(cfg, session_dir)
    env.update(_private_home_env(stage_home))
    env.pop("DISPLAY", None)
    timeout = float(os.environ.get("AITELIER_DEV_PREVIEW_WEB_TIMEOUT_SEC", "180"))
    out_file = out_dir / "index.html"
    tmp = session_dir / "tmp"
    write_private_dir(tmp)
    out_path = tmp / f"web-export-{uuid.uuid4().hex[:10]}.out"
    err_path = tmp / f"web-export-{uuid.uuid4().hex[:10]}.err"
    cmd = [cfg.godot_bin, "--headless", "--path", str(proj_root),
           "--export-release", "Web", str(out_file)]
    started = time.monotonic()
    last_formal = 0.0
    with out_path.open("wb") as fout, err_path.open("wb") as ferr:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fout,
                                    stderr=ferr, process_group=0, close_fds=True,
                                    env=env)
        except FileNotFoundError as exc:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise PreviewError("runtime_absent", "GODOT_BIN is not available",
                               status="failed", blocked_by="runtime_absent") from exc
    try:
        while proc.poll() is None:
            now = time.monotonic()
            if cancel is not None and cancel.is_set():
                _terminate_own_child(proc)
                shutil.rmtree(out_dir, ignore_errors=True)
                raise RequestCancelled()
            if formal_check is not None and now - last_formal >= cfg.formal_poll_sec:
                last_formal = now
                formal = formal_check()
                if formal.get("formal_demand"):
                    _terminate_own_child(proc)
                    shutil.rmtree(out_dir, ignore_errors=True)
                    raise FormalPark(formal, waited_sec=now - started,
                                     wait_timeout_sec=timeout)
            if now - started >= timeout:
                _terminate_own_child(proc)
                shutil.rmtree(out_dir, ignore_errors=True)
                raise PreviewError(
                    "web_export_timeout",
                    f"Web export timed out after {timeout}s",
                    status="failed", blocked_by="runtime_absent")
            time.sleep(min(0.05, cfg.formal_poll_sec))
        returncode = proc.returncode
    finally:
        if proc.poll() is None:
            _terminate_own_child(proc)
    err = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
    files = []
    total_files = 0
    if out_dir.is_dir():
        for p in sorted(out_dir.rglob("*")):
            if p.is_file() and not p.is_symlink():
                total_files += 1
                if len(files) < 16:
                    rel = p.relative_to(out_dir).as_posix()
                    files.append({"name": rel, "bytes": p.stat().st_size,
                                  "sha256": sha256_file(p)})
    exported = returncode == 0 and out_file.is_file() and not out_file.is_symlink()
    result = {"exported": exported, "returncode": returncode,
              "dir": str(out_dir), "files": files, "published": False,
              "templates_visible": bool(templates),
              "truncated": total_files > len(files)}
    if not exported:
        result["stderr_tail"] = bounded_text(err, 512)
    for p in (out_path, err_path):
        try:
            p.unlink()
        except OSError:
            pass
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
    except OSError:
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


def verify_process_record(record) -> dict:
    """Prove a recorded process is OUR live process before ever signalling it."""
    if not isinstance(record, dict):
        return {"status": "unknown", "reason": "invalid process record"}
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
    markers = record.get("cmd_markers")
    if not isinstance(markers, list) or not markers or \
            not all(isinstance(m, str) and m for m in markers):
        return {"status": "unknown", "reason": "missing expected cmdline markers"}
    if any(m not in cmd for m in markers):
        return {"status": "unknown", "reason": "cmdline does not match expected role"}
    role = record.get("role")
    if role not in ("godot", "xvfb", "watcher"):
        return {"status": "unknown", "reason": "unknown recorded role"}
    return {"status": "live", "reason": ""}


def _record_process(role: str, proc: subprocess.Popen, pgid: int,
                    markers: list[str]) -> dict:
    info = proc_identity(proc.pid)
    return {"role": role, "pid": proc.pid, "pgid": pgid,
            "boot_id": boot_id(),
            "process_start_ticks": info["start_ticks"] if info else None,
            "cmd_markers": [str(m) for m in markers if str(m)]}


def _signal_verified(verified: list[dict], sig: int) -> bool:
    killed = False
    groups: set[int] = set()
    for p in verified:
        pid, pgid = p.get("pid"), p.get("pgid")
        if isinstance(pgid, int) and isinstance(pid, int) and pid == pgid and \
                pgid > 1 and pgid != os.getpgrp():
            groups.add(pgid)
    for pgid in groups:
        try:
            os.killpg(pgid, sig)
            killed = True
        except OSError:
            pass
    for p in verified:
        pid = p.get("pid")
        if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
            continue
        # A verified group leader already received the group signal.
        if p.get("pid") == p.get("pgid") and p.get("pgid") in groups:
            continue
        try:
            os.kill(pid, sig)
            killed = True
        except OSError:
            pass
    return killed


def _cleanup_spawned(procs: list[dict]) -> None:
    def any_live() -> bool:
        return any(verify_process_record(p)["status"] == "live" for p in procs)

    live = [p for p in procs if verify_process_record(p)["status"] == "live"]
    _signal_verified(live, signal.SIGTERM)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and any_live():
        time.sleep(0.05)
    live = [p for p in procs if verify_process_record(p)["status"] == "live"]
    if live:
        _signal_verified(live, signal.SIGKILL)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and any_live():
            time.sleep(0.05)


def _watcher_command(session_dir: Path, cfg: Config) -> list[str]:
    return [sys.executable, "-m", "aitelier.dev_preview", "_watch",
            str(session_dir), str(cfg.state_root),
            str(cfg.formal_owners_db), str(cfg.deployment_lock),
            str(cfg.formal_poll_sec), str(cfg.stop_wait_sec)]


def start_runtime(cfg: Config, session_dir: Path, session_id: str,
                  generation: int, mode: str) -> dict:
    render = ensure_render_backend(cfg)
    source = session_dir / "source"
    if not (source / "project.godot").is_file():
        raise PreviewError("runtime_start_failed", "session source has no project.godot",
                           status="failed", blocked_by="runtime_absent")
    create_session_layout(session_dir)
    control_dir = session_dir / "tmp" / "control"
    write_private_dir(control_dir)
    for old in control_dir.iterdir():
        if old.is_file():
            try:
                old.unlink()
            except OSError:
                pass
    env = private_session_env(cfg, session_dir)
    env["AITELIER_DEV_PREVIEW_CONTROL_DIR"] = str(control_dir)
    env["AITELIER_DEV_PREVIEW_GENERATION"] = str(generation)
    logs = session_dir / "logs"
    procs: list[dict] = []
    display = None
    xvfb = None
    godot = None
    try:
        if mode == "windowed":
            display = _choose_display(session_id)
            disp_log = (logs / "display.log").open("ab", buffering=0)
            try:
                xvfb = subprocess.Popen(
                    [cfg.xvfb_bin, display, "-screen", "0", f"{cfg.resolution}x24",
                     "-nolisten", "tcp"],
                    stdin=subprocess.DEVNULL, stdout=disp_log,
                    stderr=subprocess.STDOUT, process_group=0, close_fds=True,
                    env=env)
            except FileNotFoundError as exc:
                raise PreviewError("runtime_absent",
                                   "Xvfb display helper is not available",
                                   status="failed", blocked_by="runtime_absent") from exc
            finally:
                disp_log.close()
            procs.append(_record_process("xvfb", xvfb, xvfb.pid, [display]))
            n = display.lstrip(":")
            deadline = time.monotonic() + cfg.display_ready_sec
            while time.monotonic() < deadline:
                if xvfb.poll() is not None:
                    raise PreviewError("runtime_absent",
                                       "Xvfb display helper exited during startup",
                                       status="failed", blocked_by="runtime_absent")
                if Path(f"/tmp/.X11-unix/X{n}").exists():
                    break
                time.sleep(0.02)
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
        out_log = (logs / "stdout.log").open("ab", buffering=0)
        err_log = (logs / "stderr.log").open("ab", buffering=0)
        try:
            godot = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=out_log, stderr=err_log,
                process_group=pgid if pgid else 0, close_fds=True, env=env)
        except FileNotFoundError as exc:
            raise PreviewError("runtime_absent", "GODOT_BIN is not available",
                               status="failed", blocked_by="runtime_absent") from exc
        finally:
            out_log.close()
            err_log.close()
        actual_pgid = pgid if pgid else godot.pid
        procs.append(_record_process("godot", godot, actual_pgid, [str(source)]))
        ready_path = control_dir / "ready.json"
        deadline = time.monotonic() + cfg.start_wait_sec
        ready = False
        while time.monotonic() < deadline:
            if godot.poll() is not None:
                break
            if ready_path.is_file():
                try:
                    json.loads(ready_path.read_text(encoding="utf-8"))
                    ready = True
                    break
                except (OSError, json.JSONDecodeError):
                    pass
            time.sleep(0.02)
        if not ready:
            tail = ""
            try:
                tail = bounded_text((logs / "stderr.log").read_text(encoding="utf-8",
                                                                   errors="replace"), 512)
            except OSError:
                pass
            raise PreviewError("runtime_start_failed",
                               "runtime did not become ready: " + (tail or "no ready signal"),
                               status="failed", blocked_by="runtime_absent")
    except BaseException:
        _cleanup_spawned(procs)
        raise
    gl_device = None
    try:
        recent = (logs / "stderr.log").read_text(encoding="utf-8", errors="replace")[-8192:]
        m = _GL_DEVICE_RE.search(recent)
        if m:
            gl_device = m.group(1).strip()[:80]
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


def start_watcher(cfg: Config, session_dir: Path, session_id: str) -> dict:
    """Start the per-session resident formal-demand watcher (own process group).

    Minimal env, no render slot/GPU/formal lock. The caller records it in the
    session runtime processes so stop/park kills it and saves state while
    holding the session lock (the watcher blocks on that lock to park).
    """
    logs = session_dir / "logs"
    wenv = minimal_base_env()
    wenv.update({"PYTHONPATH": str(REPO_ROOT),
                 "HOME": str(session_dir / "home"),
                 "TMPDIR": str(session_dir / "tmp"),
                 "PYTHONDONTWRITEBYTECODE": "1"})
    wlog = (logs / "watcher.log").open("ab", buffering=0)
    try:
        watcher = subprocess.Popen(
            _watcher_command(session_dir, cfg), stdin=subprocess.DEVNULL,
            stdout=wlog, stderr=subprocess.STDOUT, process_group=0,
            close_fds=True, env=wenv, cwd=str(session_dir / "tmp"))
    except OSError as exc:
        raise PreviewError("runtime_start_failed",
                           f"watcher could not start: {exc}",
                           status="failed", blocked_by="runtime_absent") from exc
    finally:
        wlog.close()
    return _record_process("watcher", watcher, watcher.pid,
                           ["_watch", str(session_dir)])


def runtime_alive(runtime: dict | None) -> bool:
    if not isinstance(runtime, dict) or runtime.get("state") != "running":
        return False
    procs = runtime.get("processes") or []
    godot = next((p for p in procs if isinstance(p, dict) and p.get("role") == "godot"), None)
    if godot is None:
        return False
    return verify_process_record(godot)["status"] == "live"


def watcher_alive(runtime: dict | None) -> bool:
    if not isinstance(runtime, dict):
        return False
    procs = runtime.get("processes") or []
    watcher = next((p for p in procs if isinstance(p, dict) and p.get("role") == "watcher"), None)
    return watcher is not None and verify_process_record(watcher)["status"] == "live"


def stop_runtime(cfg: Config, runtime: dict | None, reason: str = "stopped") -> dict:
    """Stop only verified own processes; never trust stored pgid alone."""
    if not isinstance(runtime, dict):
        return {"stopped": True, "residual_processes": [], "residual_records": [],
                "killed": False}
    procs = [p for p in (runtime.get("processes") or []) if isinstance(p, dict)]
    if not procs and runtime.get("pid"):
        # Incomplete/tampered fallback record carries no proof -> unknown residual.
        procs = [{"role": "godot", "pid": runtime.get("pid"),
                  "pgid": runtime.get("pgid"),
                  "boot_id": runtime.get("boot_id"),
                  "process_start_ticks": runtime.get("process_start_ticks"),
                  "cmd_markers": runtime.get("cmd_markers")}]
    if not procs:
        return {"stopped": True, "residual_processes": [], "residual_records": [],
                "killed": False}

    def verified() -> list[dict]:
        return [p for p in procs if verify_process_record(p)["status"] == "live"]

    killed = _signal_verified(verified(), signal.SIGTERM)
    deadline = time.monotonic() + cfg.stop_wait_sec
    while time.monotonic() < deadline and verified():
        time.sleep(0.05)
    if verified():
        killed = _signal_verified(verified(), signal.SIGKILL) or killed
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and verified():
            time.sleep(0.05)
    residual_records = []
    residual = []
    for p in procs:
        v = verify_process_record(p)
        if v["status"] == "gone":
            continue
        rec = dict(p)
        rec["status"] = v["status"]
        rec["reason"] = v["reason"]
        residual_records.append(rec)
        residual.append({"pid": p.get("pid"), "role": p.get("role"),
                         "status": v["status"], "reason": v["reason"]})
    return {"stopped": not residual, "residual_processes": residual,
            "residual_records": residual_records, "killed": killed}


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
        kept = [p for p in (rt.get("processes") or [])
                if isinstance(p, dict) and p.get("pid") in keep_pids]
        if not kept:
            kept = list(stop_res.get("residual_records") or [])
        rt.update({"state": "failed", "processes": kept,
                   "residual_processes": stop_res.get("residual_processes") or [],
                   "residual_records": stop_res.get("residual_records") or kept,
                   "residual_unconfirmed": True,
                   "failed_reason": "residual_processes",
                   "residual_reason": reason, "last_stop_ok": False})
    return rt


def has_residual_records(runtime: dict | None) -> bool:
    if not isinstance(runtime, dict):
        return False
    if runtime.get("residual_unconfirmed") or runtime.get("residual_processes"):
        return True
    if runtime.get("state") in ("failed", "residual") and runtime.get("processes"):
        return True
    return False


# ── request/reply protocol ──────────────────────────────────────────────────
class RequestCancelled(Exception):
    pass


def parse_png_size(path: Path) -> tuple[int, int] | None:
    try:
        with path.open("rb") as fh:
            data = fh.read(64)
            total = path.stat().st_size
    except OSError:
        return None
    if total < 33 or len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or \
            data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        return None
    return int(width), int(height)


def make_request(cfg: Config, session_dir: Path, runtime: dict, generation: int,
                 runtime_actions: list[dict], cancel, formal_check) -> tuple[dict, str]:
    """Send one declarative action batch to the session's own runtime."""
    control = Path(runtime.get("control_dir") or (session_dir / "tmp" / "control"))
    write_private_dir(control)
    req_id = uuid.uuid4().hex[:16]
    request = {"id": req_id, "generation": generation,
               "pid": runtime.get("pid"), "actions": runtime_actions}
    req_path = control / f"{req_id}.request.json"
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
                if not runtime_alive(runtime):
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
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
