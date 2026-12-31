"""Resident Godot dev-preview sessions V0 (``dev-preview-session/v0``).

A small, stdlib-only, additive preview facility: an owner/attempt-scoped
resident Godot session that synchronizes an authorized git worktree into a
private per-session workspace, runs the project's own Godot process there with
private HOME/XDG/TMPDIR, arbitrates preview render actions through a separate
bounded SQLite slot ledger, and yields to formal render/deployment demand by
Read-only observation.  It is NOT a gate, never touches the formal
``owners.sqlite3`` rows, formal locks, ``godot-control`` evidence, compose,
Dockerfile, backend, CLI, or game repositories.

Entry point::

    python3 -m aitelier.dev_preview <start|check|reload|look|play|logs|stop|health> ...

Every command prints exactly one bounded JSON object (schema
``dev-preview-session/v0``, at most 16384 bytes) to stdout.  Diagnostics go to
stderr only.  Unknown sessions, a caller whose configured owner/worker/attempt/
project does not match the server-side session record, or caller-supplied
destination paths are refused with zero side effect.

Environment contract (all call-time, tests set them hermetically):

State / authorization
  AITELIER_DEV_PREVIEW_STATE_ROOT
      Preview state root (sessions, slot ledger and fence). Default:
      ``$AITELIER_HOME/dev-preview`` or ``$HOME/.AItelier/dev-preview``.
  AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS
      Path-separated (``:`` or ``,``) canonical roots a ``--worktree`` must lie
      inside. Required by ``start``.
  AITELIER_DEV_PREVIEW_WORKER_ID   worker identity (default ``worker-local``).
  AITELIER_DEV_PREVIEW_OWNER       caller owner (default ``local-owner``).
  AITELIER_DEV_PREVIEW_ATTEMPT     when set, must equal ``--attempt`` / session.
  AITELIER_DEV_PREVIEW_PROJECT     when set, must equal ``--project`` / session.
  AITELIER_DEV_PREVIEW_SECRET_PATTERNS
      Extra comma/path-separated fnmatch secret-path patterns.

Formal-demand observation (read-only; never created or modified by preview)
  AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB
      Default ``$GODOT_LIFECYCLE_DB`` or
      ``$AITELIER_HOME/godot-control/owners.sqlite3``.
  AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK
      Default ``$GODOT_DEPLOYMENT_LOCK`` or sibling
      ``deployment-admission.lock``. Missing/unreadable ledger or fence is
      treated as formal demand present (fail-closed).

Engine / display / runtime
  GODOT_BIN (default ``godot``), AITELIER_DEV_PREVIEW_XVFB_BIN (default
  ``Xvfb``), AITELIER_DEV_PREVIEW_ENGINE_IMAGE_DIGEST (optional pinned digest
  used instead of the engine binary SHA-256), AITELIER_DEV_PREVIEW_RES
  (default ``1280x720``), AITELIER_DEV_PREVIEW_RENDER_BACKEND (V0 ``cpu``;
  explicit ``gpu`` fails when no render node is openable), and bounded timings:
  AITELIER_DEV_PREVIEW_START_WAIT_SEC, AITELIER_DEV_PREVIEW_DISPLAY_READY_SEC,
  AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC, AITELIER_DEV_PREVIEW_STOP_WAIT_SEC,
  AITELIER_DEV_PREVIEW_SLOT_POLL_SEC, AITELIER_DEV_PREVIEW_FORMAL_POLL_SEC,
  AITELIER_DEV_PREVIEW_LOG_TAIL_BYTES.

Preview slot pool
  AITELIER_PREVIEW_SLOTS (1..2, default 1; values outside 1..2 are refused),
  AITELIER_PREVIEW_LEASE_SEC (default 30),
  AITELIER_PREVIEW_HEARTBEAT_SEC (default lease/3 capped at 5),
  AITELIER_PREVIEW_QUEUE_MAX (default 4),
  AITELIER_PREVIEW_QUEUE_WAIT_SEC (default 10; ``<= 0`` disables queuing).

Runtime protocol
  The resident process receives a private control directory via
  ``AITELIER_DEV_PREVIEW_CONTROL_DIR``; the session injects a small autoload
  probe (``_aitelier_preview_probe.gd``) into the session copy only (never the
  source worktree).  ``look``/``play`` write one ``<id>.request.json`` and wait
  for ``<id>.reply.json`` holding a state snapshot, input receipt and PNGs saved
  under the session's private ``tmp/``; the worker hashes/copies them into
  server-chosen paths under the session's own ``evidence/`` directory.  Tests
  substitute a fake ``GODOT_BIN`` implementing the same protocol.

The ``git`` executable must be on PATH (the packaged ``aitelier-godot:latest``
image does not ship git; mount/provide it or add it in a separately coordinated
image change -- the preview refuses source inspection when git is absent).
"""
from __future__ import annotations

SCHEMA = "dev-preview-session/v0"
CACHE_FORMAT_VERSION = "dev-preview-cache/v0"
RESPONSE_BYTES_LIMIT = 16384
DEFAULT_LOG_TAIL_BYTES = 4096
DEFAULT_ACTION_MAX = 32
PROBE_FILENAME = "_aitelier_preview_probe.gd"
PROBE_AUTOLOAD_NAME = "_AItelierPreviewProbe"
PROBE_AUTOLOAD_LINE = '_AItelierPreviewProbe="*res://_aitelier_preview_probe.gd"'
