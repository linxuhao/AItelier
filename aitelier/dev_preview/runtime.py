"""Engine runtime, check/cache, private display/process group and observation."""
from __future__ import annotations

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
import time
import uuid
from pathlib import Path

from . import (CACHE_FORMAT_VERSION, PROBE_AUTOLOAD_LINE, PROBE_FILENAME)
from .config import Config, PreviewError
from .envelope import (bounded_text, json_bytes, sha256_bytes, sha256_file, utc_iso,
                       write_private_dir, write_private_file)
from .slots import (FormalPark, boot_id, proc_identity, recorded_process_status)
from .source import Manifest, stage_manifest

_GL_DEVICE_RE = re.compile(r"Using Device:\s*(.+)")
_SCRIPT_ERR = re.compile(r"^SCRIPT ERROR:\s*(.*)")
_USER_ERR = re.compile(r"^(?:USER )?ERROR:\s*(.*)")
_FAILED_LOAD = re.compile(r'^ERROR: Failed to load script "(res://[^"]+)"')
_AT = re.compile(r"^\s*at:\s*(.*?)\s*\((.+?):(\d+)\)")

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


# ── engine/cache identity ───────────────────────────────────────────────────
def engine_identity(cfg: Config) -> dict:
    version = "unknown"
    try:
        cp = subprocess.run([cfg.godot_bin, "--version"], capture_output=True,
                            timeout=10)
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


def _private_home_env(home: Path) -> dict:
    xdg_data = home / ".local" / "share"
    xdg_config = home / ".config"
    xdg_cache = home / ".cache"
    for p in (home, xdg_data, xdg_config, xdg_cache):
        write_private_dir(p)
    return {"HOME": str(home), "XDG_DATA_HOME": str(xdg_data),
            "XDG_CONFIG_HOME": str(xdg_config), "XDG_CACHE_HOME": str(xdg_cache)}


def private_session_env(cfg: Config, session_dir: Path) -> dict:
    env = dict(os.environ)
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
    env.pop("WAYLAND_DISPLAY", None)
    return env


def create_session_layout(session_dir: Path) -> None:
    for sub in ("source", "home", "xdg/data", "xdg/config", "xdg/cache",
                "tmp", "logs", "evidence", "cache", "tmp/control"):
        write_private_dir(session_dir / sub)


# ── probe injection (session copy only) ─────────────────────────────────────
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
			"error": "generation mismatch", "generation": _gen})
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


def compile_staged(cfg: Config, stage_dir: Path, proj_root: Path,
                   timeout: float | None = None) -> dict:
    """Cold + authoritative warm headless import on a private staged copy."""
    timeout = timeout or float(os.environ.get("AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC", "120"))
    home = stage_dir / "home"
    env = private_session_env(cfg, stage_dir)
    env.update(_private_home_env(home))
    env.pop("DISPLAY", None)
    cold = _run_engine(cfg, ["--headless", "--path", str(proj_root), "--import"],
                       env, timeout)
    warm = _run_engine(cfg, ["--headless", "--path", str(proj_root), "--import"],
                       env, timeout)
    warm_err = (warm.stderr or b"").decode("utf-8", "replace")
    cold_err = (cold.stderr or b"").decode("utf-8", "replace")
    warm_out = (warm.stdout or b"").decode("utf-8", "replace")
    errors = [e for e in parse_errors(warm_err) if e.get("kind") in ("parse", "load")]
    if not errors:
        # A cold-pass parse fault is still a source fault, never swallowed.
        cold_parse = [e for e in parse_errors(cold_err) if e.get("kind") in ("parse", "load")]
        if warm.returncode == 0 and not cold_parse:
            pass
        elif warm.returncode == 0:
            errors = cold_parse
    if not errors and warm.returncode != 0:
        errors = [{"kind": "engine", "file": None, "line": None,
                   "msg": f"godot --import exited {warm.returncode}"}]
    passed = not errors and warm.returncode == 0
    return {
        "compile_ok": passed,
        "errors": errors[:32],
        "returncode": warm.returncode,
        "stderr_tail": bounded_text(warm_err, 1024),
        "stdout_tail": bounded_text(warm_out, 512),
    }


def import_session(cfg: Config, session_dir: Path, generation: int,
                   timeout: float | None = None) -> dict:
    timeout = timeout or float(os.environ.get("AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC", "120"))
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


def _seal_cache_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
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
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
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
                mode = 0o700 if (os.lstat(p).st_mode & 0o111) else 0o600
                try:
                    os.chmod(p, mode)
                except OSError:
                    pass
    else:
        dst.mkdir(parents=True, mode=0o700)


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


def resolve_session_cache(cfg: Config, session_dir: Path, manifest: Manifest,
                          *, reuse_requested: bool) -> dict:
    """Reuse only under exact cache identity; mismatches replace + fresh import."""
    target = cache_identity(cfg, manifest.project_config_sha256)
    cache_root = session_dir / "cache"
    ident_path = cache_root / "identity.json"
    prev = None
    if ident_path.is_file():
        try:
            prev = json.loads(ident_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prev = None
    prev_key = prev.get("cache_key") if isinstance(prev, dict) else None
    entry = cache_root / "godot_cache"
    if prev_key and prev_key == target["cache_key"] and entry.is_dir():
        _copy_cache_tree(entry, session_dir / "source" / ".godot")
        return {"cache_key": target["cache_key"], "reused": True,
                "fresh_import": False, "requested_reuse": bool(reuse_requested),
                "identity_mismatch": False, "code": None,
                "engine_version": target["engine_version"],
                "engine_digest": target["engine_digest"],
                "project_config_sha256": target["project_config_sha256"],
                "cache_format": target["cache_format"]}
    mismatch = bool(reuse_requested and prev_key is not None and
                    prev_key != target["cache_key"])
    # Mismatch: discard/replace ONLY this session's own .godot cache.
    if (session_dir / "source" / ".godot").exists():
        shutil.rmtree(session_dir / "source" / ".godot", ignore_errors=True)
    for p in (cache_root / "godot_cache", ident_path):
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
            "fresh_import": True, "requested_reuse": bool(reuse_requested),
            "identity_mismatch": mismatch,
            "code": "cache_identity_mismatch" if mismatch else None,
            "previous_cache_key": prev_key,
            "engine_version": target["engine_version"],
            "engine_digest": target["engine_digest"],
            "project_config_sha256": target["project_config_sha256"],
            "cache_format": target["cache_format"]}


def run_web_export(cfg: Config, session_dir: Path, proj_root: Path,
                   stage_home: Path) -> dict:
    out_dir = session_dir / "evidence" / "web"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    write_private_dir(out_dir)
    env = private_session_env(cfg, session_dir)
    env.update(_private_home_env(stage_home))
    env.pop("DISPLAY", None)
    timeout = float(os.environ.get("AITELIER_DEV_PREVIEW_WEB_TIMEOUT_SEC", "180"))
    out_file = out_dir / "index.html"
    cp = _run_engine(cfg, ["--headless", "--path", str(proj_root),
                           "--export-release", "Web", str(out_file)],
                     env, timeout)
    err = (cp.stderr or b"").decode("utf-8", "replace")
    files = []
    if out_dir.is_dir():
        for p in sorted(out_dir.rglob("*")):
            if p.is_file() and not p.is_symlink():
                rel = p.relative_to(out_dir).as_posix()
                if len(files) < 16:
                    files.append({"name": rel, "bytes": p.stat().st_size,
                                  "sha256": sha256_file(p)})
    exported = cp.returncode == 0 and out_file.is_file() and not out_file.is_symlink()
    result = {"exported": exported, "returncode": cp.returncode,
              "dir": str(out_dir), "files": files, "published": False,
              "truncated": len(list(out_dir.rglob("*"))) > len(files)}
    if not exported:
        result["stderr_tail"] = bounded_text(err, 512)
    return result


# ── render backend / private display / process group ────────────────────────
def ensure_render_backend(cfg: Config) -> dict:
    if cfg.render_backend != "gpu":
        return {"render_backend": "cpu", "render_gl_device": "llvmpipe"}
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


def _record_process(role: str, proc: subprocess.Popen, pgid: int) -> dict:
    info = proc_identity(proc.pid)
    return {"role": role, "pid": proc.pid, "pgid": pgid, "boot_id": boot_id(),
            "process_start_ticks": info["start_ticks"] if info else None}


def _cleanup_spawned(procs: list[dict]) -> None:
    for p in reversed(procs):
        st = recorded_process_status(p["pid"], p.get("process_start_ticks"),
                                     p.get("boot_id"))
        if st != "live":
            continue
        pgid = p.get("pgid") or p["pid"]
        try:
            if pgid > 1 and pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGTERM)
            else:
                os.kill(p["pid"], signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if all(recorded_process_status(p["pid"], p.get("process_start_ticks"),
                                       p.get("boot_id")) != "live" for p in procs):
            return
        time.sleep(0.05)
    for p in reversed(procs):
        if recorded_process_status(p["pid"], p.get("process_start_ticks"),
                                   p.get("boot_id")) == "live":
            pgid = p.get("pgid") or p["pid"]
            try:
                if pgid > 1 and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    os.kill(p["pid"], signal.SIGKILL)
            except OSError:
                pass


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
            procs.append(_record_process("xvfb", xvfb, xvfb.pid))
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
        procs.append(_record_process("godot", godot, actual_pgid))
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
    if gl_device is None and mode == "windowed":
        gl_device = render["render_gl_device"]
    return {
        "state": "running",
        "pid": procs[-1]["pid"],
        "pgid": procs[-1]["pgid"],
        "started_utc": utc_iso(None),
        "generation": generation,
        "mode": mode,
        "display": display,
        "render_backend": render["render_backend"],
        "render_gl_device": gl_device,
        "processes": procs,
        "control_dir": str(control_dir),
    }


def runtime_alive(runtime: dict | None) -> bool:
    if not isinstance(runtime, dict) or runtime.get("state") != "running":
        return False
    procs = runtime.get("processes") or []
    godot = next((p for p in procs if p.get("role") == "godot"), None)
    if godot is None:
        return False
    return recorded_process_status(godot["pid"], godot.get("process_start_ticks"),
                                   godot.get("boot_id")) == "live"


def stop_runtime(cfg: Config, runtime: dict | None, reason: str = "stopped") -> dict:
    """Stop only this session's recorded own process group; verify exit."""
    if not isinstance(runtime, dict):
        return {"stopped": True, "residual_processes": [], "killed": False}
    procs = list(runtime.get("processes") or [])
    if not procs and runtime.get("pid"):
        procs = [{"role": "godot", "pid": runtime.get("pid"),
                  "pgid": runtime.get("pgid") or runtime.get("pid")}]
    if not procs:
        return {"stopped": True, "residual_processes": [], "killed": False}

    def statuses() -> dict[str, list[dict]]:
        live, residual = [], []
        for p in procs:
            st = recorded_process_status(p.get("pid"), p.get("process_start_ticks"),
                                         p.get("boot_id"))
            if st == "live":
                live.append({**p, "status": st})
            elif st == "unknown":
                residual.append({**p, "status": st})
        return {"live": live, "residual": residual}

    cur_boot = boot_id()
    verified_groups: set[int] = set()
    for p in procs:
        st = recorded_process_status(p.get("pid"), p.get("process_start_ticks"),
                                     p.get("boot_id"))
        if st != "live":
            continue
        if p.get("boot_id") != cur_boot:
            continue
        pgid = p.get("pgid") or p["pid"]
        if pgid > 1 and pgid != os.getpgrp():
            verified_groups.add(pgid)
    killed = False
    for pgid in verified_groups:
        try:
            os.killpg(pgid, signal.SIGTERM)
            killed = True
        except ProcessLookupError:
            pass
        except OSError:
            pass
    # Individual verified pids in case a process left its group.
    for p in procs:
        st = recorded_process_status(p.get("pid"), p.get("process_start_ticks"),
                                     p.get("boot_id"))
        if st == "live" and p.get("boot_id") == cur_boot and p["pid"] != os.getpid():
            try:
                os.kill(p["pid"], signal.SIGTERM)
            except OSError:
                pass
    deadline = time.monotonic() + cfg.stop_wait_sec
    while time.monotonic() < deadline:
        s = statuses()
        if not s["live"]:
            break
        time.sleep(0.05)
    s = statuses()
    if s["live"]:
        for pgid in verified_groups:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        for p in s["live"]:
            try:
                os.kill(p["pid"], signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            s = statuses()
            if not s["live"]:
                break
            time.sleep(0.05)
    s = statuses()
    residual = [{"pid": p.get("pid"), "role": p.get("role"),
                 "status": "live" if p in s["live"] else "unknown"}
                for p in procs
                if recorded_process_status(p.get("pid"), p.get("process_start_ticks"),
                                           p.get("boot_id")) != "gone"]
    return {"stopped": not residual, "residual_processes": residual,
            "killed": killed}


# ── request/reply protocol ──────────────────────────────────────────────────
class RequestCancelled(Exception):
    pass


def parse_png_size(path: Path) -> tuple[int, int] | None:
    try:
        with path.open("rb") as fh:
            head = fh.read(24)
    except OSError:
        return None
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", head[16:24])
    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        return None
    return int(width), int(height)


def make_request(cfg: Config, session_dir: Path, runtime: dict, generation: int,
                 runtime_actions: list[dict], cancel, formal_check) -> dict:
    """Send one declarative action batch to the session's own runtime."""
    control = Path(runtime.get("control_dir") or (session_dir / "tmp" / "control"))
    write_private_dir(control)
    req_id = uuid.uuid4().hex[:16]
    request = {"id": req_id, "generation": generation, "actions": runtime_actions}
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
                    return reply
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
