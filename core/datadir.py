"""Single authority for the AItelier data directory.

Every persistent path (databases, workspaces, projects, configs, locks,
debug log) derives from :func:`aitelier_home`. Production composition
(api/dependencies.py) and the CLI resolve paths HERE; nothing else may call
``Path.home()`` or hardcode ``.AItelier`` — tests/unit/test_datadir_guardrail.py
enforces it. Components (DBManager, WorkspaceManager) REQUIRE explicit paths,
so production data is unreachable by accident: a test that forgets to pass a
tmp path fails loudly instead of silently opening ~/.AItelier (which is how
the test suite once fought the live backend — the orphaned-claim storm).

Resolution is call-time (not import-time) so an env override set early in a
process — e.g. tests/conftest.py isolating AITELIER_HOME before app import —
is honored regardless of import order.
"""
from __future__ import annotations

import os
from pathlib import Path


def aitelier_home() -> Path:
    """The data root: $AITELIER_HOME, else the production ~/.AItelier."""
    return Path(os.getenv("AITELIER_HOME") or Path.home() / ".AItelier")


def db_path() -> str:
    return os.getenv("DPE_DB_PATH") or str(aitelier_home() / "aitelier.db")


def skillflow_db_path() -> str:
    return os.getenv("SKILLFLOW_DB_PATH") or str(aitelier_home() / "skillflow.db")


def workspaces_dir() -> Path:
    return Path(os.getenv("DPE_WS_PATH") or aitelier_home() / "workspaces")


def projects_dir() -> Path:
    return Path(os.getenv("DPE_PROJECTS_PATH") or aitelier_home() / "projects")


def worktrees_dir() -> Path:
    """Per-run git worktrees. OUTSIDE every source checkout, deliberately.

    A run tree inside the repository it was cut from would be seen by that
    repository's own tooling (and by `git add -A`), which is the failure this
    whole mechanism exists to remove. Under the data root, so it is on the
    mounted volume and resolves to the same absolute path on host and in the
    container.
    """
    return aitelier_home() / "worktrees"


def isolation_locks_dir() -> Path:
    """Per-run provisioning lock files (kernel advisory locks).

    Under the shared data root so every caller process that provisions one run
    (the launch API, the poller, a resume) resolves the SAME absolute path, and
    therefore the same lock inode, on host and in the container. Separate from
    the worktrees it guards: it must outlive any single run's tree and must
    never be created inside a checkout.
    """
    return aitelier_home() / "isolation-locks"



def configs_dir() -> Path:
    return aitelier_home() / "configs"


def tools_dir() -> Path:
    """Generated tools authored by pipeline_forge (persisted, boot-scanned)."""
    return aitelier_home() / "tools"


def capabilities_dir() -> Path:
    """Generated capability definitions (persisted, boot-scanned). Third
    instance of the same pattern as tools_dir/configs_dir."""
    return aitelier_home() / "capabilities"


def meta_dir() -> Path:
    return aitelier_home() / "meta"


def cache_stats_sidecar_path() -> Path:
    """Derived per-run token/cache aggregates for the dashboard (api/_cache_stats).

    A SIDECAR on purpose, not a table in the State database: this file holds
    nothing but values derived from the per-project trace databases, it is
    written on the read path, and a dashboard read must never contend with a
    State write for the state_* tables' lock. Deleting it costs one inline
    recomputation and nothing else (api/_cache_stats.py documents the contract).
    """
    return Path(os.getenv("AITELIER_CACHE_STATS_DB")
                or aitelier_home() / "cache-stats.db")


def token_usage_db_path() -> Path:
    """Tokens per day over every model call (core/token_usage). NOT derived data: the
    live rows exist nowhere else."""
    return aitelier_home() / "token-usage.db"


def scratch_dir() -> Path:
    return aitelier_home() / "scratch"


def native_context_dir() -> Path:
    """Durable native observations and recovery fences, outside workspace Git."""
    return aitelier_home() / "native_context"


def logs_dir() -> Path:
    """Diagnostic artifacts that outlive one request (stack dumps, traces).

    Under the data root, so the directory is on the mounted volume and resolves
    to the same absolute path on the host and in the container.
    """
    return aitelier_home() / "logs"


def semantic_index_control_dir() -> Path:
    """Small host/sidecar demand ledger, outside all agent worktrees."""
    return aitelier_home() / "semantic-index-control"


def godot_control_dir() -> Path:
    """Shared Godot owner ledger and deployment-admission fence."""
    return aitelier_home() / "godot-control"


def state_report_store_dir() -> Path:
    """Content-addressed copies of terminal external-attempt reports."""
    return aitelier_home() / "state-report-evidence"


def writing_bench_dir() -> Path:
    """Operator policy and immutable writing artifacts, outside source checkouts."""
    return aitelier_home() / "writing-bench"


def driver_tokens_dir() -> Path:
    """CLIENT-side per-driver token files (docs/driver-identity.md): one
    ``<driver_id>.token`` (0600) per LAN driver in a 0700 directory. Not part of
    the server data dir: the server stores only HMAC hashes."""
    return Path(os.getenv("AITELIER_DRIVER_TOKENS_DIR") or Path.home() / ".aitelier-drivers")


def owner_secrets_dir() -> Path:
    """The owner's ``~/.aitelier-secrets`` as the steward's chat channel plugins read it
    (step 19: integrations/dsh-channel-slack and dsh-channel-wechat take their tokens
    from ``homedir()``/.aitelier-secrets). Deliberately no env override: the plugins
    honour none, so an override here would load a plugin whose tokens it cannot find.
    Tests isolate it by setting HOME, which Path.home() follows."""
    return Path.home() / ".aitelier-secrets"
