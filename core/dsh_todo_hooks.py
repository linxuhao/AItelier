"""AItelier's side of the dsh_todo package (integrations/dsh-director/todo/dsh_todo).

dsh_todo imports nothing from AItelier; it asks its host for six hooks (dsh_todo/hooks.py).
This module is that host module, so the todo runtime runs exactly the policy it ran as
core/todo_*.py:

* `DeferralLedger`, `read_absence` - the gate pipeline's own (core.gate_deferral), including its
  AITELIER_GATE_DEFERRAL_* tunables.
* `candidate_rejection` - core.state_report_integrity.validate_external_semantics, imported
  lazily at `finish` as before; its StateConflict becomes the `report_rejected` reason, and any
  other exception stays the CLI's `internal` refusal.
* `TEMPLATES_DIR` - the repository's todo_templates/, the directory core/todo_templates.py
  defaulted to (the templates are not moved in this step).
* `bundle_bases` - optional newest-first present platform-custody commits for the driver's
  project, read over HTTP from State's project-scoped `bundle_bases` read; any failure returns
  None so `finish` falls back to a full bundle.

Two ways in. In-process (the core.todo_* forwards): `install()`. The driver's
`python -m dsh_todo`, run from `TODO_ROOT`: the environment `CLI_ENV` (core/dsh_driver.py).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

from core.gate_deferral import DeferralLedger, read_absence  # noqa: F401 - the hooks dsh_todo reads

REPO_ROOT = Path(__file__).resolve().parents[1]
#: The directory that holds the dsh_todo package: the CLI's cwd, and what the forwards import from.
TODO_ROOT = REPO_ROOT / "integrations" / "dsh-director" / "todo"
#: DSH_TODO_HOOKS_PATH lets the CLI import this module from TODO_ROOT, outside the repository root.
CLI_ENV = {"DSH_TODO_HOOKS": __name__, "DSH_TODO_HOOKS_PATH": str(REPO_ROOT)}
TEMPLATES_DIR = REPO_ROOT / "todo_templates"


#: This deployment's older names for dsh_todo's settings, honoured after the package's own
#: DSH_TODO_<name> so existing tests and drivers that set them keep working.
LEGACY_SETTINGS = {"STATE_DIR": "AITELIER_DSH_STATE_DIR", "TEMPLATES": "AITELIER_TODO_TEMPLATES",
                   "CLOCK_OVERRIDE": "AITELIER_TODO_CLOCK_OVERRIDE"}


def setting(name: str) -> str | None:
    """dsh_todo's settings hook: DSH_TODO_<name>, else this deployment's legacy name."""
    return os.environ.get("DSH_TODO_" + name) or os.environ.get(LEGACY_SETTINGS.get(name, ""), "") or None


def candidate_rejection(report_bytes: bytes, status: str, artifact: str | None) -> str | None:
    from core.state_graph import StateConflict
    from core.state_report_integrity import validate_external_semantics
    try:
        validate_external_semantics(report_bytes, status, artifact)
    except StateConflict as exc:
        return str(exc)
    return None


BUNDLE_BASES_PATH = "/api/state/query/bundle_bases"
BUNDLE_BASES_LIMIT = 40
BUNDLE_BASES_TIMEOUT_SEC = 10.0
BUNDLE_BASES_MAX_RESPONSE = 1 << 20
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")


def _driver_token() -> str:
    """The driver token from the environment, else from AITELIER_DRIVER_TOKEN_FILE.

    Raises RuntimeError with a short, secret-free reason when no token is configured
    or the configured file cannot be read.
    """
    token = (os.environ.get("AITELIER_DRIVER_TOKEN") or "").strip()
    if token:
        return token
    path = (os.environ.get("AITELIER_DRIVER_TOKEN_FILE") or "").strip()
    if not path:
        raise RuntimeError("token not configured")
    try:
        token = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError, RuntimeError):
        raise RuntimeError("token file unreadable") from None
    if not token:
        raise RuntimeError("token file empty")
    return token


def bundle_bases() -> list[str]:
    """Host-supplied candidate base commits for a delta finish bundle.

    Reads the project-scoped State read ``bundle_bases`` (newest first, at most
    40). Failures raise RuntimeError carrying a short reason (HTTP status or an
    exception/validation name, never the URL or token), which the CLI records
    visibly in ``bundle_fallback_reason`` while falling back to a full bundle.
    This hook never writes to disk or State.
    """
    base = (os.environ.get("AITELIER_URL") or "").strip()
    project = (os.environ.get("AITELIER_DSH_PROJECT") or "").strip()
    if not base or not project:
        raise RuntimeError("not configured")
    token = _driver_token()
    body = json.dumps({"project_id": project, "limit": BUNDLE_BASES_LIMIT}).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + BUNDLE_BASES_PATH, data=body, method="POST",
        headers={"Content-Type": "application/json", "X-AItelier-Driver-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=BUNDLE_BASES_TIMEOUT_SEC) as response:
            raw = response.read(BUNDLE_BASES_MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from None
    except Exception as exc:  # noqa: BLE001 - report only the exception name, never URL/token
        raise RuntimeError(type(exc).__name__) from None
    if len(raw) > BUNDLE_BASES_MAX_RESPONSE:
        raise RuntimeError("response too large")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RuntimeError("invalid JSON") from None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("bases"), list):
        raise RuntimeError("invalid response")
    commits = []
    for entry in parsed["bases"]:
        commit = entry.get("commit_sha") if isinstance(entry, dict) else None
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            raise RuntimeError("invalid response")
        commits.append(commit)
    return commits


def install() -> None:
    """Make `dsh_todo` importable and select these hooks, before any dsh_todo module is imported.

    sys.path, not a pip install: the production venv stays as it is, and the bind-mounted /app
    and the host checkout see the package as soon as the checkout has it. Appended, so it
    shadows nothing. Not through os.environ, which every subprocess would inherit."""
    if str(TODO_ROOT) not in sys.path:
        sys.path.append(str(TODO_ROOT))
    import dsh_todo
    if dsh_todo.HOOKS is None:
        dsh_todo.HOOKS = __name__
