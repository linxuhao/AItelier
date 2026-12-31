#!/usr/bin/env python3
"""Compute the AItelier gate plan for a diff.

Stdlib only, and a pure planner: it prints the plan as JSON and never executes a
job, so it cannot run pytest on the host.  Each job is a separate entry with an
argv and a reason.  Running the plan is the caller's business, in a throwaway
container.

Examples::

    python scripts/gate_modes.py --mode targeted --changed tests/unit/test_x.py
    python scripts/gate_modes.py --mode merge --changed core/ai_router.py
    python scripts/gate_modes.py --mode full
    python scripts/gate_modes.py --mode light --risk-class local-non-shared-state-edit ...

The targeted rule: every changed path must be under tests/, docs/ or design/,
be a Markdown file anywhere, or be a Python file whose executable AST is
identical before and after (docstrings normalised to ``ast.Pass``; comments do
not enter the AST).  Anything else refuses the targeted mode by name.

The whole-tree guards run in every targeted plan except a diff of EXISTING
pytest test files, which cannot change what the guards read: every changed path
must be a pytest file under tests/ that is not a guard module itself, nothing may
be added, deleted or renamed, and git must positively report status ``M`` for
each of them.  A path git does not report (untracked, for example) is not proven
and keeps the guards.

The light rule (owner-approved risk-tiered development gate, 2026-12-31) is
opt-in and never inferred from ordinary code.  Light mode requires two
resolved, distinct base and tip commit revisions, the complete UNFILTERED
base..tip name-status scope and full diff digest (exact SHA-256 of the diff
text), and exact agreement with the declared changed paths: any omitted or
extra path, or any added/deleted/renamed status (including an added test file
or an affected-test listed outside the complete modified diff), is refused.

The caller must name one concrete low-risk class in ``LOW_RISK_CLASSES``:
``provider-error-classification`` (only the named pure provider-error
classification symbols in ``core/ai_router.py`` and ``core/llm_quota.py``;
imports, retry/failover policy, routing, cooldowns, auth and ``AIGateway`` are
outside), ``presentational-ui-text`` (only static presentational stylesheets
``web/src/app.css`` and ``cli/tui/styles.tcss``) or
``local-non-shared-state-edit`` (only the named local completion-display
symbols in ``cli/completer.py``).  Python boundaries are enforced by AST symbol
line coverage of both blobs plus forbidden added tokens; globs are
path-component-safe and never cross ``/``.  Auxiliary paths are existing
modified pytest files and a non-executable documentation allowlist
(``docs/*.md``, ``design/*.md``, ``tests/README.md``, ``README.md``) -- never
prompt templates, ``AGENTS.md`` or app configs.  Every changed path must be a
modification (git status ``M``), the path count stays within
``MAX_LIGHT_PATHS``, and the plan fails closed on any missing proof.

Same-diff evidence must bind both ``diff_id`` and ``reviewed_diff_id`` to
``traceability.diff_identity``; name a positive ``failure_reproduction``
(outcome ``reproduced_before_fix``) and ``smoke_verification`` (outcome
``passed``) each referencing an existing non-empty retained file; list
existing modified pytest ``affected_tests`` from the complete diff; give a
meaningful ``author`` and a different meaningful ``reviewer`` with
``review_verdict`` ``approved``; give ``rollback_plan`` status ``available``;
and give ``full_regression_record`` status ``recorded``.  Emergency service
recovery may set ``emergency_recovery``: it uses the same short gate and the
same evidence bar, adds a post-recovery full regression requirement, and if
that regression is red the change is diagnosed or rolled back.

High-risk changes -- State data writes, auth/security/permission, persistence
migrations, cross-project concurrency/scheduling, deployment mechanisms, or any
unknown/unbounded/scope-expanding diff -- refuse the light mode by name and
prescribe the full strict gate.  ``merge``/``full`` remain the whole-tree
python gate and keep the existing real quiescence, owner, identity and resource
protections unchanged; existing targeted/merge/full behaviour and guards are
untouched, and missing git never raises for merge/full planning.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

PYTEST = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
PYTEST_PLAIN = ["python", "-m", "pytest", "tests"]

WHOLE_TREE_GUARDS = [
    "tests/unit/test_truncation_is_not_a_formatting_mistake.py",
    "tests/unit/test_prose_corruption_catalog.py",
]
ALLOWED_TREE_PREFIXES = ("tests/", "docs/", "design/")

# Risk-tiered development gate: the ONLY classes that may ever take the light
# path.  The default is the full strict gate; ordinary code is never inferred
# low-risk.  Each class is a bounded allowlist of existing files (modifications
# only), plus auxiliary existing pytest/Markdown files.
MAX_LIGHT_PATHS = 8
LOW_RISK_CLASSES: dict[str, dict] = {
    "provider-error-classification": {
        "kind": "python-symbols",
        "files": {
            "core/ai_router.py": (
                "_raise_if_empty_native",
                "_raise_if_refused",
                "_is_spent_credit",
                "_is_retired_model",
                "is_provider_failure",
                "_is_request_shaped",
            ),
            "core/llm_quota.py": (
                "_QUOTA_RESET_RE",
                "_SPENT_WINDOW_RE",
                "_QUOTA_RESET_IN_RE",
                "_SPEND_LIMIT_RE",
                "_REGAIN_ACCESS_RE",
                "is_quota_exhausted",
                "is_spend_limit_refusal",
                "quota_reset_at",
            ),
        },
        "forbidden_added": (
            "import ",
            "__import__",
            "open(",
            "exec(",
            "eval(",
            "subprocess",
            "sqlite",
            "socket",
            "requests",
            "httpx",
            "urllib",
            "os.system",
            "sys.modules",
            "path(",
            ".write(",
            ".unlink(",
            "os.remove",
            "shutil",
            "aigateway",
            "failover_exceptions",
            "retryable_exceptions",
            "service_tier",
            "_failover",
            "_fallback",
            "scheduler",
        ),
        "what": (
            "Explicit provider/endpoint error classification inside the named pure "
            "symbols only; imports, retry/failover policy, routing, cooldowns, auth "
            "and AIGateway are outside the class."
        ),
    },
    "presentational-ui-text": {
        "kind": "static-text",
        "files": {
            "web/src/app.css": None,
            "cli/tui/styles.tcss": None,
        },
        "forbidden_added": (
            "@import",
            "javascript:",
            "expression(",
            "<script",
            "</style",
            "url(",
        ),
        "what": (
            "Static presentational stylesheet text only; no executable code, API, "
            "shared state, auth, scheduling or prompt template."
        ),
    },
    "local-non-shared-state-edit": {
        "kind": "python-symbols",
        "files": {
            "cli/completer.py": ("_get_bottom_toolbar", "ContextAwareCompleter"),
        },
        "forbidden_added": (
            "import ",
            "__import__",
            "open(",
            "exec(",
            "eval(",
            "subprocess",
            "sqlite",
            "socket",
            "requests",
            "httpx",
            "os.system",
            "sys.modules",
            "path(",
            ".write(",
            ".unlink(",
            "os.remove",
            "shutil",
            "state_database",
            "state_service",
            "scheduler",
        ),
        "what": (
            "Local CLI completion display helpers inside the named symbols only; "
            "module-level shared state, sessions and imports are outside the class."
        ),
    },
}

# Non-executable documentation allowlist.  Prompt templates (templates/,
# agent_configs/, configs/, AGENTS.md) are deliberately excluded.
NON_EXECUTABLE_DOC_PATTERNS = (
    "docs/*.md",
    "design/*.md",
    "tests/README.md",
    "README.md",
)

# High-risk categories always refuse the light path, whatever class the caller
# names.  They keep the full strict gate and its quiescence, owner, identity and
# resource protections.
HIGH_RISK_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "state-data-writes",
        (
            "core/state_*.py",
            "core/state_*.sql",
            "core/db_manager.py",
            "core/registration_transaction.py",
            "core/frozen_attempt.py",
            "core/todo_runtime.py",
        ),
    ),
    (
        "auth-security-permission",
        (
            "api/auth*.py",
            "api/main.py",
            "core/cf_access.py",
            "core/security_jail.py",
            "core/driver_credentials.py",
            "core/message_secret_guard.py",
            "core/env_scrub.py",
            "core/*auth*.py",
        ),
    ),
    (
        "persistence-migrations",
        (
            "*.sql",
            "**/*.sql",
            "migrations/**",
            "core/*migration*.py",
            "core/state_schema_*.py",
            "core/output_migration.py",
            "core/release_gate_migration.py",
        ),
    ),
    (
        "cross-project-concurrency-scheduling",
        (
            "core/scheduler.py",
            "core/run_driver.py",
            "core/drivers.py",
            "core/dsh_driver.py",
            "core/dsh_host.py",
            "core/run_resources.py",
            "core/run_isolation.py",
            "core/gate_deferral.py",
            "core/loop_stack_watchdog.py",
            "core/off_loop_sqlite.py",
            "core/workspace_manager.py",
        ),
    ),
    (
        "deployment-mechanisms",
        (
            "Dockerfile",
            "Dockerfile.*",
            "docker-compose*.yml",
            "docker-compose*.yaml",
            "docker/**",
            "deploy/**",
            "pyproject.toml",
            "requirements*.txt",
            "requirements.lock",
            ".github/**",
            "*.service",
            "*.timer",
            "**/*.service",
            "**/*.timer",
        ),
    ),
)

LIGHT_EVIDENCE_KEYS = (
    "diff_id",
    "reviewed_diff_id",
    "failure_reproduction",
    "affected_tests",
    "author",
    "reviewer",
    "review_verdict",
    "smoke_verification",
    "rollback_plan",
    "full_regression_record",
)

NEGATIVE_OR_PLACEHOLDER_VALUES = frozenset(
    {
        "",
        "-",
        "none",
        "null",
        "n/a",
        "na",
        "unknown",
        "failed",
        "fail",
        "unavailable",
        "never",
        "not run",
        "not-run",
        "not_run",
        "skipped",
        "missing",
        "no",
        "false",
        "pending",
    }
)


def normalise(path: str) -> Optional[str]:
    """Return a repo-relative POSIX path, or None for an unsafe path."""
    candidate = path.strip().strip('"').replace("\\", "/")
    parsed = PurePosixPath(candidate)
    if not candidate or parsed.is_absolute() or ".." in parsed.parts:
        return None
    return parsed.as_posix()


def strip_docstrings(tree: ast.AST) -> ast.AST:
    """Replace docstrings with ``pass`` while leaving executable code intact."""
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            body[0] = ast.Pass()
    return tree


def executable_ast(source: str) -> str:
    """Fingerprint executable Python; comments and docstrings are invisible."""
    return ast.dump(strip_docstrings(ast.parse(source)), include_attributes=False)


def git_source(path: str, base: str, root: Path) -> Optional[str]:
    """Read a blob from git; None means absent or git unavailable."""
    try:
        proc = subprocess.run(
            ["git", "show", f"{base}:{path}"],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def has_git_diff(path: str, base: str, root: Path) -> bool:
    """Whether a product Python path really differs from the base ref."""
    try:
        proc = subprocess.run(
            ["git", "diff", "--quiet", base, "--", path],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return False
    return proc.returncode == 1


def file_source(path: str, root: Path) -> Optional[str]:
    """Read the post-diff blob from the tree; None means the file is gone."""
    target = root / path
    if not target.is_file():
        return None
    return target.read_text(encoding="utf-8", errors="replace")


def classify_changed_paths(
    changed_paths: Iterable[str],
    *,
    root: Optional[Path] = None,
    base: str = "HEAD",
    old_sources: Optional[Mapping[str, Optional[str]]] = None,
    unproven_paths: Iterable[str] = (),
) -> list[str]:
    """Return the sorted paths that forbid the targeted mode.

    ``old_sources`` lets callers inject pre-diff blobs (value None = absent)
    instead of reading git.  Passing changed paths and blobs directly is the
    cheap, hermetic way to use this function; the CLI falls back to git.
    ``unproven_paths`` are product Python paths with no demonstrable diff: a
    bare path on a clean checkout cannot claim the comment-only exemption.
    """
    tree = Path(root) if root is not None else REPO_ROOT
    offenders: list[str] = []
    unproven = set(unproven_paths)
    for raw in sorted(set(changed_paths)):
        path = normalise(raw)
        if path is None:
            offenders.append(raw)
            continue
        if path in unproven:
            offenders.append(path)
            continue
        if path.startswith(ALLOWED_TREE_PREFIXES) or path.lower().endswith(".md"):
            continue
        if path.endswith(".py"):
            if old_sources is not None and path in old_sources:
                before = old_sources[path]
            else:
                before = git_source(path, base, tree)
            after = file_source(path, tree)
            if before is not None and after is not None:
                try:
                    if executable_ast(before) == executable_ast(after):
                        continue
                except (SyntaxError, ValueError):
                    # An unparsable blob cannot prove that only prose changed.
                    pass
        offenders.append(path)
    return offenders


def is_pytest_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.startswith("tests/") and path.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def changed_status_from_git(
    paths: Iterable[str], base: str = "HEAD", root: Optional[Path] = None
) -> Optional[dict[str, str]]:
    """Status letter per changed path, from ``git diff --name-status``.

    ``None`` means git could not answer (no paths, or the command failed), which
    keeps the whole-tree guards.  Paths git does not report at all (untracked,
    for example) are absent from the mapping for the same reason: unproven.
    """
    tree = Path(root) if root is not None else REPO_ROOT
    wanted = [path for path in (normalise(p) for p in paths) if path]
    if not wanted:
        return None
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-status", "--no-renames", base, "--", *wanted],
            cwd=tree,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode:
        return None
    status: dict[str, str] = {}
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0].strip()
        path = normalise(parts[-1])
        if code and path:
            status[path] = code
    return status


def guards_required(
    changed_paths: Iterable[str],
    *,
    changed_status: Optional[Mapping[str, str]] = None,
) -> bool:
    """Whether the whole-tree guards must run for this targeted diff.

    The guards read HEAD's ``core/`` + ``templates/`` tree,
    ``tools/prose_corruptions/*``, the truncation fixtures and each other, so
    only a diff of EXISTING pytest test files provably cannot change them.  Any
    doubt — an added, deleted or renamed path, a guard module, a non-test path,
    or no positive git status — requires the guards.
    """
    paths = [normalise(raw) for raw in changed_paths]
    if not paths or changed_status is None:
        return True
    status = {}
    for raw, code in changed_status.items():
        path = normalise(raw)
        if path is not None:
            status[path] = code
    for path in paths:
        if path is None or not is_pytest_file(path):
            return True
        if path in WHOLE_TREE_GUARDS:
            return True
        if status.get(path) != "M":
            return True
    return False


def _glob_parts(path_parts: tuple[str, ...], pattern_parts: tuple[str, ...]) -> bool:
    if not pattern_parts:
        return not path_parts
    head = pattern_parts[0]
    if head == "**":
        return _glob_parts(path_parts, pattern_parts[1:]) or (
            bool(path_parts) and _glob_parts(path_parts[1:], pattern_parts)
        )
    if not path_parts:
        return False
    if not fnmatch.fnmatchcase(path_parts[0], head):
        return False
    return _glob_parts(path_parts[1:], pattern_parts[1:])


def path_matches(path: str, pattern: str) -> bool:
    """Match a repo-relative POSIX path; globs never cross ``/``."""
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if not any(ch in pattern for ch in "*?["):
        return path == pattern
    return _glob_parts(
        PurePosixPath(path).parts, PurePosixPath(pattern).parts
    )


def classify_high_risk(paths: Iterable[str]) -> dict[str, list[str]]:
    """Return ``{category: [paths]}`` for every high-risk rule a path hits."""
    hits: dict[str, list[str]] = {}
    for raw in paths:
        path = normalise(raw)
        if path is None:
            continue
        for category, patterns in HIGH_RISK_RULES:
            if any(path_matches(path, pattern) for pattern in patterns):
                hits.setdefault(category, []).append(path)
    return {category: sorted(set(items)) for category, items in hits.items()}


def diff_identity(
    changed_paths: Iterable[str],
    *,
    base: str = "HEAD",
    tip: str = "HEAD",
    changed_status: Optional[Mapping[str, str]] = None,
    diff_digest: Optional[str] = None,
) -> str:
    """Stable identity of one complete diff: revisions, paths, statuses, digest."""
    paths = sorted({normalise(path) or path for path in changed_paths})
    wanted = set(paths)
    status: Optional[dict[str, str]] = None
    if changed_status is not None:
        status = {}
        for raw, code in sorted(changed_status.items()):
            path = normalise(raw) or raw
            if path in wanted:
                status[path] = code
    payload = {
        "base": base,
        "tip": tip,
        "changed_paths": paths,
        "changed_status": status,
        "diff_digest": diff_digest,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def diff_digest_of(diff_text: str) -> str:
    """SHA-256 of the exact complete unified diff text bytes."""
    return hashlib.sha256(
        diff_text.encode("utf-8", errors="surrogateescape")
    ).hexdigest()


def parse_unified_diff(diff_text: str) -> dict[str, dict]:
    """Parse a complete unified diff into per-path changed line numbers."""
    changes: dict[str, dict] = {}
    current: Optional[str] = None
    old_line = 0
    new_line = 0
    in_hunk = False
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            payload = raw[len("diff --git ") :]
            path: Optional[str] = None
            if " b/" in payload:
                path = normalise(payload.split(" b/", 1)[1])
            if path is None:
                path = f"__unparsed__:{payload}"
            current = path
            changes.setdefault(
                path,
                {"added": [], "removed": [], "binary": False, "hunks": 0},
            )
            old_line = new_line = 0
            in_hunk = False
            continue
        if current is None:
            continue
        entry = changes[current]
        if raw.startswith("GIT binary patch") or raw.startswith("Binary files "):
            entry["binary"] = True
            in_hunk = False
            continue
        if raw.startswith("@@"):
            match = re.match(
                r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", raw
            )
            if not match:
                entry["binary"] = True
                in_hunk = False
                continue
            old_line = int(match.group(1))
            new_line = int(match.group(3))
            entry["hunks"] += 1
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if raw.startswith("\\ No newline"):
            continue
        if raw.startswith("-"):
            entry["removed"].append((old_line, raw[1:]))
            old_line += 1
        elif raw.startswith("+"):
            entry["added"].append((new_line, raw[1:]))
            new_line += 1
        elif raw.startswith(" "):
            old_line += 1
            new_line += 1
        elif raw == "":
            continue
        else:
            entry["binary"] = True
            in_hunk = False
    return changes


def _symbol_line_coverage(source: str, allowed_names: Iterable[str]) -> set[int]:
    """Line numbers of module-level named symbols (functions/assignments)."""
    names = set(allowed_names)
    tree = ast.parse(source)
    covered: set[int] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name not in names or node.end_lineno is None:
                continue
            start = min(
                [node.lineno] + [item.lineno for item in node.decorator_list]
            )
            covered.update(range(start, node.end_lineno + 1))
        elif isinstance(node, ast.Assign):
            targets = [
                target.id
                for target in node.targets
                if isinstance(target, ast.Name)
            ]
            if any(name in names for name in targets) and node.end_lineno:
                covered.update(range(node.lineno, node.end_lineno + 1))
        elif isinstance(node, ast.AnnAssign):
            target = node.target
            if (
                isinstance(target, ast.Name)
                and target.id in names
                and node.end_lineno
            ):
                covered.update(range(node.lineno, node.end_lineno + 1))
    return covered


def validate_light_behavior(
    path: str,
    spec: Mapping[str, object],
    old_source: Optional[str],
    new_source: Optional[str],
    entry: Optional[Mapping[str, object]],
) -> list[str]:
    """Prove the diff stays inside the class's bounded symbols/text rules."""
    problems: list[str] = []
    if not entry:
        return [f"{path}: no unified diff section in the complete diff"]
    if entry.get("binary"):
        problems.append(f"{path}: binary or unparsable diff is not provable")
        return problems
    if not entry.get("hunks"):
        problems.append(f"{path}: diff has no hunk")
        return problems
    added = list(entry.get("added") or [])
    removed = list(entry.get("removed") or [])
    if not added and not removed:
        problems.append(f"{path}: diff has no changed lines")
        return problems
    added_text = "\n".join(text for _, text in added).lower()
    for token in spec.get("forbidden_added", ()):  # type: ignore[union-attr]
        if token.lower() in added_text:
            problems.append(
                f"{path}: added line carries disallowed token {token!r}"
            )
    if spec.get("kind") != "python-symbols":
        return problems
    if old_source is None or new_source is None:
        problems.append(
            f"{path}: pre/post blobs are missing; low-risk boundary unproven"
        )
        return problems
    allowed_names = spec["files"][path]  # type: ignore[index]
    try:
        old_covered = _symbol_line_coverage(old_source, allowed_names)
        new_covered = _symbol_line_coverage(new_source, allowed_names)
    except (SyntaxError, ValueError) as exc:
        problems.append(f"{path}: unparsable Python blob ({exc.__class__.__name__})")
        return problems
    for lineno, _ in removed:
        if lineno not in old_covered:
            problems.append(
                f"{path}: removed line {lineno} is outside the allowed symbols"
            )
            break
    for lineno, _ in added:
        if lineno not in new_covered:
            problems.append(
                f"{path}: added line {lineno} is outside the allowed symbols"
            )
            break
    return problems


def _is_meaningful_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    return text.casefold() not in NEGATIVE_OR_PLACEHOLDER_VALUES


def _is_commit_id(value: object) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value)
    )


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-fA-F]{64}", value))


def _reference_file_exists(reference: object, root: Path) -> bool:
    if not _is_meaningful_text(reference):
        return False
    text = str(reference).strip()
    candidate = Path(text)
    if not candidate.is_absolute():
        path = normalise(text)
        if path is None:
            return False
        candidate = root / path
    try:
        return candidate.is_file() and candidate.stat().st_size > 0
    except OSError:
        return False


def _file_exists_at_tip(
    path: str,
    *,
    tip: str,
    root: Path,
    new_sources: Optional[Mapping[str, Optional[str]]],
) -> bool:
    if new_sources is not None and path in new_sources:
        return new_sources[path] is not None
    source = git_source(path, tip, root)
    if source is not None:
        return True
    try:
        return (root / path).is_file()
    except OSError:
        return False


def validate_light_evidence(
    evidence: Optional[Mapping[str, object]],
    *,
    expected_diff_id: str,
    changed_status: Mapping[str, str],
    tip: str,
    root: Path,
    new_sources: Optional[Mapping[str, Optional[str]]] = None,
) -> tuple[dict, list[str], list[str]]:
    """Validate verifiable, same-diff evidence and independent review."""
    problems: list[str] = []
    missing: list[str] = []
    normalised: dict = {}
    if evidence is None or not isinstance(evidence, Mapping):
        problems.append("evidence is required and must be a mapping")
        evidence = {}

    def fail(key: str, message: str) -> None:
        if key not in missing:
            missing.append(key)
        problems.append(message)

    for key in ("diff_id", "reviewed_diff_id"):
        value = evidence.get(key)
        if not _is_meaningful_text(value):
            fail(key, f"{key} is missing")
        elif str(value).strip() != expected_diff_id:
            fail(key, f"{key} does not match this diff's traceability.diff_identity")
        normalised[key] = str(value).strip() if _is_meaningful_text(value) else ""

    for key in ("author", "reviewer"):
        value = evidence.get(key)
        if not _is_meaningful_text(value):
            fail(key, f"{key} is missing or not a real identity")
        normalised[key] = str(value).strip() if _is_meaningful_text(value) else ""

    verdict = evidence.get("review_verdict")
    if not isinstance(verdict, str) or verdict.strip().casefold() != "approved":
        fail("review_verdict", "review_verdict must be 'approved'")
        normalised["review_verdict"] = ""
    else:
        normalised["review_verdict"] = "approved"

    author = normalised.get("author", "")
    reviewer = normalised.get("reviewer", "")
    if author and reviewer and author.casefold() == reviewer.casefold():
        fail("independent_review", "reviewer must be independent of the author")

    affected = evidence.get("affected_tests")
    tests: list[str] = []
    if not isinstance(affected, (list, tuple)) or not affected:
        fail("affected_tests", "affected_tests must be a non-empty list of pytest paths")
    else:
        for raw in affected:
            path = normalise(str(raw))
            if path is None or not is_pytest_file(path):
                fail(
                    "affected_tests",
                    f"affected test {raw!r} is not a pytest path under tests/",
                )
                continue
            if changed_status.get(path) != "M":
                fail(
                    "affected_tests",
                    f"affected test {path} is not an existing modified ('M') file "
                    "in the complete base..tip diff",
                )
                continue
            if not _file_exists_at_tip(
                path, tip=tip, root=root, new_sources=new_sources
            ):
                fail("affected_tests", f"affected test {path} does not exist at tip")
                continue
            tests.append(path)
    normalised["affected_tests"] = sorted(set(tests))

    def validate_nested(
        key: str,
        field: str,
        expected: str,
        *,
        need_existing_file: bool = False,
    ) -> None:
        value = evidence.get(key)
        if not isinstance(value, Mapping):
            fail(key, f"{key} must be a mapping with {field!r} and 'reference'")
            normalised[key] = {}
            return
        token = value.get(field)
        reference = value.get("reference")
        ok = True
        if not isinstance(token, str) or token.strip().casefold() != expected:
            fail(key, f"{key}.{field} must be {expected!r}")
            ok = False
        if need_existing_file:
            if not _reference_file_exists(reference, root):
                fail(
                    key,
                    f"{key}.reference must name an existing non-empty retained file",
                )
                ok = False
        elif not _is_meaningful_text(reference):
            fail(key, f"{key}.reference is missing or a negative placeholder")
            ok = False
        normalised[key] = (
            {field: expected, "reference": str(reference).strip()} if ok else {}
        )

    validate_nested(
        "failure_reproduction",
        "outcome",
        "reproduced_before_fix",
        need_existing_file=True,
    )
    validate_nested(
        "smoke_verification",
        "outcome",
        "passed",
        need_existing_file=True,
    )
    validate_nested("rollback_plan", "status", "available")
    validate_nested("full_regression_record", "status", "recorded")
    return normalised, problems, missing


def job(name: str, argv: list[str], why: str) -> dict:
    return {"name": name, "argv": argv, "why": why}


def build_plan(
    mode: str,
    changed_paths: Iterable[str] = (),
    *,
    root: Optional[Path] = None,
    base: str = "HEAD",
    tip: Optional[str] = None,
    old_sources: Optional[Mapping[str, Optional[str]]] = None,
    new_sources: Optional[Mapping[str, Optional[str]]] = None,
    unproven_paths: Iterable[str] = (),
    changed_status: Optional[Mapping[str, str]] = None,
    diff_digest: Optional[str] = None,
    diff_text: Optional[str] = None,
    risk_class: Optional[str] = None,
    evidence: Optional[Mapping[str, object]] = None,
    emergency_recovery: bool = False,
) -> dict:
    """Build a JSON-serialisable gate plan; never executes anything.

    ``changed_status`` is git's status letter per changed path (``M`` for a
    modified tracked file).  It is injected rather than read so this function
    stays hermetic; when it is None the whole-tree guards are required for
    targeted and the light mode refuses the unproven diff.

    Every plan carries ``traceability`` (mode, base, tip, changed paths, diff
    identity and classification reasons).  ``targeted``/``merge``/``full`` keep
    their existing jobs and refusal shapes; ``light`` is the opt-in narrow
    low-risk path described in the module docstring.
    """
    paths = [normalise(p) or p for p in changed_paths]
    effective_tip = tip or "HEAD"
    identity = diff_identity(
        paths,
        base=base,
        tip=effective_tip,
        changed_status=changed_status,
        diff_digest=diff_digest,
    )
    traceability: dict = {
        "mode": mode,
        "base": base,
        "tip": effective_tip,
        "changed_paths": paths,
        "diff_identity": identity,
        "diff_digest": diff_digest,
        "risk_class": risk_class,
        "risk_tier": None,
        "classification_reasons": [],
    }
    plan: dict = {
        "mode": mode,
        "changed_paths": paths,
        "allowed": True,
        "risk_class": risk_class,
        "risk_tier": None,
        "jobs": [],
        "traceability": traceability,
    }
    if mode not in ("targeted", "light", "merge", "full"):
        plan["allowed"] = False
        plan["risk_tier"] = "unknown"
        traceability["risk_tier"] = "unknown"
        plan["reason"] = f"unknown gate mode {mode!r}"
        traceability["classification_reasons"] = [plan["reason"]]
        return plan

    if mode == "targeted":
        plan["risk_tier"] = "targeted"
        traceability["risk_tier"] = "targeted"
        offenders = classify_changed_paths(
            paths,
            root=root,
            base=base,
            old_sources=old_sources,
            unproven_paths=unproven_paths,
        )
        if offenders:
            plan["allowed"] = False
            plan["offending_path"] = offenders[0]
            plan["offending_paths"] = offenders
            plan["prescribed_mode"] = "merge"
            plan["reason"] = (
                f"{offenders[0]} changes executable code or is outside the "
                "tests/docs/design/Markdown allowlist; targeted mode refuses it. "
                "Prescribed mode: merge (or full)."
            )
            plan["jobs"] = []
            traceability["classification_reasons"] = [plan["reason"]]
            return plan

        affected = sorted({p for p in paths if p and is_pytest_file(p)})
        if affected:
            plan["jobs"].append(
                job(
                    "affected-tests",
                    PYTEST + affected,
                    "The changed pytest files themselves; explicit files, no deselection.",
                )
            )
        if guards_required(paths, changed_status=changed_status):
            plan["jobs"].append(
                job(
                    "whole-tree-guards",
                    PYTEST + WHOLE_TREE_GUARDS,
                    "Prose/structure guards read HEAD's core/ and templates/ tree, "
                    "tools/prose_corruptions/*, the truncation fixtures and each "
                    "other; a diff that is not purely existing pytest test files "
                    "can change what they read.",
                )
            )
        traceability["classification_reasons"] = [
            "every changed path is under tests/docs/design, Markdown, or "
            "executable-AST-unchanged Python"
        ]
        return plan

    if mode == "light":
        return _build_light_plan(
            plan,
            traceability,
            paths,
            root=root,
            base=base,
            tip=effective_tip,
            identity=identity,
            old_sources=old_sources,
            new_sources=new_sources,
            changed_status=changed_status,
            diff_digest=diff_digest,
            diff_text=diff_text,
            risk_class=risk_class,
            evidence=evidence,
            emergency_recovery=emergency_recovery,
        )

    plan["risk_tier"] = "full"
    traceability["risk_tier"] = "full"
    traceability["classification_reasons"] = [
        "merge/full always schedules the whole-tree python gate; ordinary code is "
        "never inferred low-risk"
    ]
    # merge and full are the repository gate's own selection: plain
    # `pytest tests`.  Nothing is deselected, ignored or marker-filtered, and
    # the two JS suites are already selected inside it by their wrapper rows
    # (tests/integration/test_driver_node_suite_runs.py and
    # tests/integration/test_web_suite_runs.py), so a separate JS job would pay
    # them twice.
    plan["jobs"].append(
        job(
            "python-tree",
            list(PYTEST_PLAIN),
            "Plain `pytest tests`: exactly the repository gate's selection. "
            "pytest.ini is untouched and nothing is deselected, ignored or "
            "marker-filtered. The two JS suites are already selected inside this "
            "run by their wrapper rows "
            "(tests/integration/test_driver_node_suite_runs.py and "
            "tests/integration/test_web_suite_runs.py), so they need no jobs of "
            "their own.",
        )
    )
    return plan


def _refuse_light(
    plan: dict,
    traceability: dict,
    *,
    reason: str,
    risk_tier: str,
    **extra: object,
) -> dict:
    plan["allowed"] = False
    plan["risk_tier"] = risk_tier
    plan["prescribed_mode"] = "full"
    plan["reason"] = reason
    plan["jobs"] = []
    plan.update(extra)
    traceability["risk_tier"] = risk_tier
    traceability["classification_reasons"] = [reason]
    return plan


def _build_light_plan(
    plan: dict,
    traceability: dict,
    paths: list[str],
    *,
    root: Optional[Path],
    base: str,
    tip: str,
    identity: str,
    old_sources: Optional[Mapping[str, Optional[str]]],
    new_sources: Optional[Mapping[str, Optional[str]]],
    changed_status: Optional[Mapping[str, str]],
    diff_digest: Optional[str],
    diff_text: Optional[str],
    risk_class: Optional[str],
    evidence: Optional[Mapping[str, object]],
    emergency_recovery: bool,
) -> dict:
    """Apply the conservative risk-tiered light rule; refuse to full by default."""
    tree = Path(root) if root is not None else REPO_ROOT
    if not paths:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode needs a bounded non-empty changed-path set; an empty "
                "or unknown scope cannot be proven low-risk. Prescribed mode: full."
            ),
            risk_tier="full",
        )

    unsafe = [path for path in paths if normalise(path) is None]
    if unsafe:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"{unsafe[0]!r} is not a safe repo-relative path; light scope is "
                "unknown. Prescribed mode: full."
            ),
            risk_tier="full",
            offending_path=unsafe[0],
            offending_paths=unsafe,
        )

    high = classify_high_risk(paths)
    if high:
        categories = sorted(high)
        category = categories[0]
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"high-risk change category {category}: {high[category][0]} keeps "
                "the full strict gate; light mode refuses State data writes, "
                "auth/security/permission, persistence migrations, cross-project "
                "concurrency/scheduling, deployment mechanisms and any change that "
                "cannot be bounded, with real quiescence, owner, identity and "
                "resource protections unchanged. Prescribed mode: full."
            ),
            risk_tier="high",
            high_risk_categories=categories,
            high_risk_paths=high,
        )

    if not risk_class:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires an explicit named low-risk class; ordinary "
                "code is never automatically low-risk. Prescribed mode: full."
            ),
            risk_tier="full",
            known_low_risk_classes=sorted(LOW_RISK_CLASSES),
        )
    if risk_class not in LOW_RISK_CLASSES:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"unknown low-risk class {risk_class!r}; only the named bounded "
                "classes may take the light path. Prescribed mode: full."
            ),
            risk_tier="full",
            known_low_risk_classes=sorted(LOW_RISK_CLASSES),
        )

    if len(paths) > MAX_LIGHT_PATHS:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"scope is unbounded: {len(paths)} changed paths exceed the light "
                f"limit of {MAX_LIGHT_PATHS}. Prescribed mode: full."
            ),
            risk_tier="full",
        )

    if not (
        _is_commit_id(base) and _is_commit_id(tip) and base.casefold() != tip.casefold()
    ):
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires two distinct verified base and tip commit "
                "revisions; non-commit refs, equal revisions and unresolved tips "
                "are refused. Prescribed mode: full."
            ),
            risk_tier="full",
        )

    if changed_status is None or not isinstance(changed_status, Mapping):
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "changed paths have no complete base..tip status proof; light "
                "mode refuses unproven scope. Prescribed mode: full."
            ),
            risk_tier="full",
        )
    status: dict[str, str] = {}
    for raw, code in changed_status.items():
        path = normalise(str(raw))
        if path is None or not isinstance(code, str) or not code:
            return _refuse_light(
                plan,
                traceability,
                reason=(
                    f"complete diff status entry {raw!r} is unsafe or malformed; "
                    "Prescribed mode: full."
                ),
                risk_tier="full",
            )
        status[path] = code

    if (
        not isinstance(diff_text, str)
        or not _is_sha256(diff_digest)
        or diff_digest.casefold() != diff_digest_of(diff_text)
    ):
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires the complete base..tip diff digest and its "
                "exact content proof; a missing or mismatched digest is refused. "
                "Prescribed mode: full."
            ),
            risk_tier="full",
            missing_evidence=["diff_digest"],
        )

    declared = set(paths)
    complete = set(status)
    omitted = sorted(complete - declared)
    if omitted:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"complete base..tip diff contains omitted changed path "
                f"{omitted[0]}; declared paths must match the complete diff. "
                "Prescribed mode: full."
            ),
            risk_tier="full",
            offending_path=omitted[0],
            offending_paths=omitted,
        )
    extra = sorted(declared - complete)
    if extra:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"declared path {extra[0]} is not in the complete base..tip diff; "
                "invented or filtered scope is refused. Prescribed mode: full."
            ),
            risk_tier="full",
            offending_path=extra[0],
            offending_paths=extra,
        )

    for path in sorted(declared):
        code = status[path]
        if code != "M":
            return _refuse_light(
                plan,
                traceability,
                reason=(
                    f"{path} has status {code!r}; light mode accepts only "
                    "modifications ('M') of existing files. Additions, deletions "
                    "and renames (including a new test file) expand scope. "
                    "Prescribed mode: full."
                ),
                risk_tier="full",
                offending_path=path,
                offending_paths=[path],
            )

    parsed_diff = parse_unified_diff(diff_text)
    diff_paths = set(parsed_diff)
    omitted_diff = sorted(diff_paths - declared)
    if omitted_diff:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"complete base..tip diff contains omitted changed path "
                f"{omitted_diff[0]}; declared paths must match the complete diff. "
                "Prescribed mode: full."
            ),
            risk_tier="full",
            offending_path=omitted_diff[0],
            offending_paths=omitted_diff,
        )
    for path in sorted(declared):
        entry = parsed_diff.get(path)
        if (
            entry is None
            or entry.get("binary")
            or not entry.get("hunks")
            or (not entry.get("added") and not entry.get("removed"))
        ):
            return _refuse_light(
                plan,
                traceability,
                reason=(
                    f"{path} has no provable text diff hunk in the complete "
                    "base..tip diff; Prescribed mode: full."
                ),
                risk_tier="full",
                offending_path=path,
                offending_paths=[path],
            )

    spec = LOW_RISK_CLASSES[risk_class]
    class_files = spec["files"]
    reasons: list[str] = [
        f"declared low-risk class {risk_class}: {spec['what']}"
    ]
    in_class: list[str] = []
    out_of_class: list[str] = []
    for path in sorted(declared):
        if path in class_files:
            in_class.append(path)
            reasons.append(f"{path}: inside the bounded {risk_class} allowlist")
        elif any(
            path_matches(path, pattern)
            for pattern in NON_EXECUTABLE_DOC_PATTERNS
        ):
            reasons.append(
                f"{path}: non-executable documentation allowlist; not a prompt template"
            )
        elif is_pytest_file(path):
            reasons.append(
                f"{path}: existing modified pytest file; affected-tests regression"
            )
        else:
            out_of_class.append(path)

    if out_of_class:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"{out_of_class[0]} is outside the declared low-risk class "
                f"{risk_class!r} and the non-executable doc/test allowlist; scope "
                "expansion is refused. Prescribed mode: full."
            ),
            risk_tier="full",
            offending_path=out_of_class[0],
            offending_paths=sorted(out_of_class),
        )
    if not in_class:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"no changed path belongs to declared low-risk class {risk_class!r}; "
                "the declaration does not bound this diff. Prescribed mode: full."
            ),
            risk_tier="full",
        )

    behavior_problems: list[str] = []
    for path in in_class:
        if old_sources is not None and path in old_sources:
            old_source = old_sources[path]
        else:
            old_source = git_source(path, base, tree)
        if new_sources is not None and path in new_sources:
            new_source = new_sources[path]
        else:
            new_source = git_source(path, tip, tree)
        behavior_problems.extend(
            validate_light_behavior(
                path,
                spec,
                old_source,
                new_source,
                parsed_diff.get(path),
            )
        )
    if behavior_problems:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode cannot prove the bounded low-risk behavior: "
                + "; ".join(behavior_problems)
                + ". Prescribed mode: full."
            ),
            risk_tier="full",
            behavior_problems=behavior_problems,
        )

    normalised_evidence, problems, missing = validate_light_evidence(
        evidence,
        expected_diff_id=identity,
        changed_status=status,
        tip=tip,
        root=tree,
        new_sources=new_sources,
    )
    if problems:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires complete same-diff evidence, a positive "
                "reproduced failure record, successful short smoke/health "
                "verification, an available rollback, a recorded full-regression "
                "obligation and an independent non-author approval bound to this "
                "diff: " + "; ".join(problems) + ". Prescribed mode: full."
            ),
            risk_tier="light",
            missing_evidence=missing,
            evidence_problems=problems,
            required_evidence=list(LIGHT_EVIDENCE_KEYS),
            evidence=normalised_evidence,
        )

    changed_tests = sorted(
        {path for path in declared if is_pytest_file(path)}
        | set(normalised_evidence["affected_tests"])
    )
    plan["allowed"] = True
    plan["risk_tier"] = "light"
    plan["classification_reasons"] = reasons
    plan["evidence"] = normalised_evidence
    plan["merge_verification"] = {
        "short_smoke": normalised_evidence["smoke_verification"]["outcome"],
        "smoke_reference": normalised_evidence["smoke_verification"]["reference"],
        "rollback_ready": normalised_evidence["rollback_plan"]["status"],
        "rollback_reference": normalised_evidence["rollback_plan"]["reference"],
        "full_regression_record": normalised_evidence["full_regression_record"],
        "full_regression_deferred": True,
        "emergency_recovery": bool(emergency_recovery),
        "post_recovery_full_regression_required": bool(emergency_recovery),
        "if_full_regression_red": "diagnose or roll back",
    }
    plan["unchanged_protections"] = [
        "real quiescence",
        "owner",
        "identity",
        "resource",
    ]
    plan["jobs"].append(
        job(
            "affected-tests",
            PYTEST + changed_tests,
            "Explicit affected/regression pytest files named by the light change "
            "and its same-diff evidence; no deselection. Merge keeps short "
            "smoke/health verification and rollback readiness; full regression is "
            "batched later and recorded.",
        )
    )
    traceability["risk_tier"] = "light"
    traceability["risk_class"] = risk_class
    traceability["classification_reasons"] = reasons
    traceability["scope"] = "complete verified base..tip diff"
    return plan


def _run_git(
    args: list[str], root: Optional[Path] = None
) -> Optional[subprocess.CompletedProcess]:
    tree = Path(root) if root is not None else REPO_ROOT
    try:
        return subprocess.run(
            ["git", *args],
            cwd=tree,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return None


def git_head(root: Optional[Path] = None) -> str:
    """Resolve the checkout's HEAD sha; missing git falls back to HEAD."""
    proc = _run_git(["rev-parse", "--verify", "HEAD^{commit}"], root)
    if proc is None or proc.returncode:
        return "HEAD"
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    return text or "HEAD"


def resolve_commit(rev: str, root: Optional[Path] = None) -> Optional[str]:
    """Resolve one ref to a verified commit sha, or None."""
    if not isinstance(rev, str) or not rev.strip():
        return None
    proc = _run_git(["rev-parse", "--verify", f"{rev.strip()}^{{commit}}"], root)
    if proc is None or proc.returncode:
        return None
    sha = proc.stdout.decode("utf-8", errors="replace").strip()
    return sha if _is_commit_id(sha) and len(sha) >= 40 else None


def git_light_scope(
    base_rev: str, tip_rev: str, root: Optional[Path] = None
) -> Optional[dict]:
    """Resolve both revisions and return the complete unfiltered diff proof.

    None (light fails closed) when git is missing, either revision cannot be
    resolved to a commit, the revisions are equal or divergent, or any full
    diff/status query fails or is unparsable.
    """
    base_sha = resolve_commit(base_rev, root)
    tip_sha = resolve_commit(tip_rev, root)
    if not base_sha or not tip_sha or base_sha == tip_sha:
        return None
    ancestor = _run_git(["merge-base", "--is-ancestor", base_sha, tip_sha], root)
    if ancestor is None or ancestor.returncode != 0:
        return None
    status_proc = _run_git(
        ["diff", "--name-status", "--no-renames", base_sha, tip_sha], root
    )
    if status_proc is None or status_proc.returncode:
        return None
    status: dict[str, str] = {}
    for line in status_proc.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            return None
        code, raw_path = parts
        path = normalise(raw_path)
        if path is None or not code:
            return None
        status[path] = code
    diff_proc = _run_git(
        [
            "diff",
            "--binary",
            "--full-index",
            "--no-renames",
            "--unified=0",
            base_sha,
            tip_sha,
        ],
        root,
    )
    if diff_proc is None or diff_proc.returncode:
        return None
    diff_bytes = diff_proc.stdout
    diff_text = diff_bytes.decode("utf-8", errors="surrogateescape")
    return {
        "base": base_sha,
        "tip": tip_sha,
        "changed_status": status,
        "diff_digest": hashlib.sha256(diff_bytes).hexdigest(),
        "diff_text": diff_text,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode", choices=("targeted", "light", "merge", "full"), default="targeted"
    )
    parser.add_argument(
        "--changed",
        action="extend",
        nargs="+",
        default=[],
        metavar="PATH",
        help="changed repo-relative paths (repeatable)",
    )
    parser.add_argument("paths", nargs="*", help="changed paths, as positional arguments")
    parser.add_argument("--base", default="HEAD", help="git ref holding the pre-diff blobs")
    parser.add_argument("--tip", default=None, help="git ref/sha for the diff tip")
    parser.add_argument("--root", default=str(REPO_ROOT), help="repository checkout")
    parser.add_argument(
        "--old-source",
        action="append",
        default=[],
        metavar="PATH=FILE|PATH=-",
        help="pre-diff blob for a path (FILE contents, or - for absent); skips git",
    )
    parser.add_argument(
        "--risk-class",
        default=None,
        metavar="CLASS",
        help="explicit low-risk class for --mode light: "
        + ", ".join(sorted(LOW_RISK_CLASSES)),
    )
    parser.add_argument(
        "--diff-id",
        default=None,
        help="diff identity evidence; must match traceability.diff_identity",
    )
    parser.add_argument(
        "--reviewed-diff-id",
        default=None,
        help="diff identity the independent reviewer approved",
    )
    parser.add_argument("--failure-reference", default=None, metavar="PATH")
    parser.add_argument("--failure-outcome", default=None, metavar="TEXT")
    parser.add_argument(
        "--affected-test",
        action="append",
        default=[],
        metavar="PATH",
        help="existing modified pytest file for --mode light (repeatable)",
    )
    parser.add_argument("--author", default=None, metavar="NAME")
    parser.add_argument("--reviewer", default=None, metavar="NAME")
    parser.add_argument("--review-verdict", default=None, metavar="TEXT")
    parser.add_argument("--smoke-reference", default=None, metavar="PATH")
    parser.add_argument("--smoke-outcome", default=None, metavar="TEXT")
    parser.add_argument("--rollback-reference", default=None, metavar="TEXT")
    parser.add_argument("--rollback-status", default=None, metavar="TEXT")
    parser.add_argument("--full-regression-reference", default=None, metavar="TEXT")
    parser.add_argument("--full-regression-status", default=None, metavar="TEXT")
    parser.add_argument(
        "--emergency-recovery",
        action="store_true",
        help="service recovery short gate; requires a recorded full regression afterward",
    )
    args = parser.parse_args(argv)

    old_sources: dict[str, Optional[str]] = {}
    for item in args.old_source:
        path, _, filename = item.partition("=")
        if not filename:
            parser.error(f"--old-source needs PATH=FILE or PATH=- : {item!r}")
        if filename == "-":
            old_sources[path] = None
        else:
            old_sources[path] = Path(filename).read_text(
                encoding="utf-8", errors="replace"
            )

    root = Path(args.root)
    all_paths = [*args.changed, *args.paths]
    unproven: list[str] = []
    changed_status: Optional[dict[str, str]] = None
    diff_digest: Optional[str] = None
    diff_text: Optional[str] = None
    effective_base = args.base
    effective_tip = args.tip or git_head(root)
    if args.mode == "targeted":
        for raw in all_paths:
            path = normalise(raw)
            if (
                path
                and path.endswith(".py")
                and not path.startswith(ALLOWED_TREE_PREFIXES)
                and path not in old_sources
                and not has_git_diff(path, args.base, root)
            ):
                unproven.append(path)
        changed_status = changed_status_from_git(all_paths, args.base, root)
    elif args.mode == "light":
        requested_tip = args.tip if args.tip is not None else "HEAD"
        scope = git_light_scope(args.base, requested_tip, root)
        if scope is None:
            changed_status = None
            diff_digest = None
            diff_text = None
            effective_tip = args.tip or ""
        else:
            effective_base = scope["base"]
            effective_tip = scope["tip"]
            changed_status = scope["changed_status"]
            diff_digest = scope["diff_digest"]
            diff_text = scope["diff_text"]

    evidence: Optional[dict[str, object]] = None
    if args.mode == "light":
        evidence = {
            "diff_id": args.diff_id,
            "reviewed_diff_id": args.reviewed_diff_id,
            "failure_reproduction": {
                "reference": args.failure_reference,
                "outcome": args.failure_outcome,
            },
            "affected_tests": list(args.affected_test),
            "author": args.author,
            "reviewer": args.reviewer,
            "review_verdict": args.review_verdict,
            "smoke_verification": {
                "reference": args.smoke_reference,
                "outcome": args.smoke_outcome,
            },
            "rollback_plan": {
                "reference": args.rollback_reference,
                "status": args.rollback_status,
            },
            "full_regression_record": {
                "reference": args.full_regression_reference,
                "status": args.full_regression_status,
            },
        }

    plan = build_plan(
        args.mode,
        all_paths,
        root=root,
        base=effective_base,
        tip=effective_tip,
        old_sources=old_sources,
        unproven_paths=unproven,
        changed_status=changed_status,
        diff_digest=diff_digest,
        diff_text=diff_text,
        risk_class=args.risk_class,
        evidence=evidence,
        emergency_recovery=bool(args.emergency_recovery),
    )
    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
