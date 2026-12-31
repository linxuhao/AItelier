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
opt-in and never inferred from ordinary code.  Light mode exclusively verifies
Git object proofs in the repository: it resolves distinct base and tip commit
shas, computes the complete UNFILTERED base..tip name-status scope (NUL-exact
Git filenames with final NUL required, duplicates/ambiguous or non-canonical
paths refused), full diff digest (exact SHA-256 of the diff text) and reads
pre/post blobs with ``git show``.  Caller-supplied source overrides are ignored
in light, and fabricated revisions or caller scope/digest/text that disagree
with Git refuse; the plan only reports verified scope after those object reads
succeed.  Declared paths must exactly match the complete diff: any omitted/
extra path, any added/deleted/renamed status (including a new test file), or an
affected-test outside the complete modified diff is refused.

The caller must name one explicit low-risk class in ``LOW_RISK_CLASSES``:
``provider-error-classification`` accepts ONLY changes to named module-level
declarative constant/regex assignments in ``core/llm_quota.py`` whose RHS is
pure literal data or ``re.compile(literal string[, flags])``; every import,
function, class and other statement must be AST-identical, and each symbol's
kind must stay the same (function/PR logic changes always take the full gate).
``presentational-ui-text`` accepts only static stylesheet text in
``web/src/app.css`` and ``cli/tui/styles.tcss`` with token bans;
``local-non-shared-state-edit`` accepts only static non-executable local TUI
stylesheet text in ``cli/tui/styles.tcss`` (no Python/local-state function
bodies anywhere).  Globs are path-component safe and never cross ``/``.
Auxiliary paths are existing modified pytest files and a non-executable
documentation allowlist (``docs/*.md``, ``design/*.md``, ``tests/README.md``,
``README.md``) -- never prompt templates, ``AGENTS.md`` or app configs.  Every
changed path must be a modification (git status ``M``), the path count stays
within ``MAX_LIGHT_PATHS``, and the plan fails closed on any missing proof.

Evidence must be distinct retained structured JSON records in the evidence
mapping, each bound to the reviewed ``diff_id``/``traceability.diff_identity``
and ``tip`` commit and carrying ``role``, ``diff_id``, ``tip``, ``outcome`` and
``reference``: ``failure_reproduction`` (``reproduced_before_fix``),
``smoke_verification`` (``passed``), ``review`` (``approved`` with meaningful
distinct ``author``/``reviewer``, ``reviewed_diff_id`` and ``reviewed_commit``),
``rollback_plan`` (``available``) and ``full_regression_record`` (``recorded``
or ``deferred`` with ``binding`` equal to the reviewed diff_id in BOTH outcomes).
Each record's ``reference`` must name a distinct existing non-empty retained
JSON or Markdown supporting artifact (not another evidence record) that is
itself bound to the reviewed diff_id and tip commit and demonstrates the same
role/outcome (JSON artifacts carry role/diff_id/tip/outcome, plus review
identity/verdict and full-regression binding; Markdown reports must contain
the diff_id, tip, role/outcome markers and review identities).  Reusing one
file for two roles, non-JSON/README files and nonexistent references refuse;
``affected_tests`` must list existing modified pytest files from the complete
diff.  Optional mirror author/reviewer/verdict/reviewed-diff-id fields, when
supplied, must agree with the review record.  Emergency service recovery uses
the same short gate and evidence bar, adds a post-recovery full regression
requirement, and if that regression is red the change is diagnosed or rolled
back.

Trust boundary: the planner verifies that files exist, parse as JSON/Markdown,
carry consistent role/diff_id/tip/outcome/binding/identity fields and are
distinct; it does NOT cryptographically prove that external events happened or
that a reviewer identity is unforgeable -- forgery resistance still requires a
trusted review/evidence source outside this planner.

High-risk changes -- State data writes, auth/security/permission, persistence
migrations, cross-project concurrency/scheduling, deployment mechanisms, or any
unknown/unbounded/scope-expanding diff -- refuse the light mode by name and
prescribe the full strict gate.  Arbitrary code changes always take the full
gate; ordinary/unknown code is never automatically low-risk.  ``merge``/``full``
remain the whole-tree python gate and keep the existing real quiescence, owner,
identity and resource protections unchanged; existing targeted/merge/full
behaviour and guards are untouched, and missing git never raises for merge/full
planning.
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
        "kind": "declarative-python",
        "files": {
            "core/llm_quota.py": (
                "_QUOTA_RESET_RE",
                "_SPENT_WINDOW_RE",
                "_QUOTA_RESET_IN_RE",
                "_SPEND_LIMIT_RE",
                "_REGAIN_ACCESS_RE",
            ),
        },
        "what": (
            "Only the named module-level declarative constant/regex assignments "
            "in core/llm_quota.py (literal string data or re.compile of literal "
            "string constants); imports, functions, classes and every other "
            "statement must be AST-identical. Function/PR logic changes take the "
            "full gate."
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
        "kind": "static-text",
        "files": {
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
            "Explicitly safe non-executable local TUI stylesheet text only; "
            "Python/function/local-state code changes always take the full gate."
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
    "failure_reproduction",
    "affected_tests",
    "review",
    "smoke_verification",
    "rollback_plan",
    "full_regression_record",
)

LIGHT_RECORD_ROLES: dict[str, tuple[str, ...]] = {
    "failure_reproduction": ("reproduced_before_fix",),
    "smoke_verification": ("passed",),
    "review": ("approved",),
    "rollback_plan": ("available",),
    "full_regression_record": ("recorded", "deferred"),
}

REGEX_FLAG_NAMES = frozenset(
    {"IGNORECASE", "I", "MULTILINE", "M", "DOTALL", "S", "VERBOSE", "X", "ASCII", "A"}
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


def strict_path(path: str) -> Optional[str]:
    """Exact canonical repo-relative Git path; never strip or collide.

    Rejects leading/trailing whitespace, control characters, quotes and
    backslashes, absolute/unsafe forms and any raw form that differs from its
    canonical POSIX spelling.
    """
    if not isinstance(path, str) or not path:
        return None
    if path != path.strip():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return None
    if any(ch in path for ch in ('"', "'", "\\")):
        return None
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or ".." in parsed.parts or "." in parsed.parts:
        return None
    if parsed.as_posix() != path:
        return None
    return path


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
        if len(parts) != 2:
            return None
        code = parts[0].strip()
        path = strict_path(parts[1])
        if not code or path is None or path in status:
            return None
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
                candidate = payload.split(" b/", 1)[1]
                if strict_path(candidate) is not None:
                    path = candidate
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


def _is_regex_flag_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return not isinstance(node.value, bool)
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "re"
        and node.attr in REGEX_FLAG_NAMES
    ):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_regex_flag_expr(node.left) and _is_regex_flag_expr(node.right)
    return False


def _is_literal_data(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return node.value is not Ellipsis
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        return isinstance(node.operand, ast.Constant) and isinstance(
            node.operand.value, (int, float)
        )
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_literal_data(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (key is None or _is_literal_data(key)) and _is_literal_data(value)
            for key, value in zip(node.keys, node.values)
        )
    return False


def _declarative_rhs_problems(node: ast.AST) -> list[str]:
    if _is_literal_data(node):
        return []
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        and node.func.attr == "compile"
    ):
        problems: list[str] = []
        if node.keywords:
            problems.append("re.compile keywords are not literal declarative data")
        if not node.args or not (
            isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            problems.append("re.compile first argument must be a literal string")
        for extra in node.args[1:]:
            if not _is_regex_flag_expr(extra):
                problems.append("re.compile flags must be literal flag expressions")
        return problems
    return [
        "RHS must be pure literal data or re.compile(literal string[, flags])"
    ]


def _declarative_ast_view(
    source: str, allowed_names: Iterable[str]
) -> tuple[str, dict[str, str], dict[str, tuple[int, int]], list[str]]:
    """Canonical AST with allowed constant values masked; all else exact."""
    problems: list[str] = []
    values: dict[str, str] = {}
    spans: dict[str, tuple[int, int]] = {}
    allowed = set(allowed_names)
    tree = ast.parse(source)
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in allowed
        ):
            name = node.targets[0].id
            if name in values:
                problems.append(f"duplicate declarative constant assignment {name!r}")
            problems.extend(
                f"{name}: {problem}"
                for problem in _declarative_rhs_problems(node.value)
            )
            values[name] = ast.dump(node.value, include_attributes=False)
            end = node.end_lineno or node.lineno
            spans[name] = (node.lineno, end)
            node.value = ast.Constant(value="__LIGHT_ALLOWED_CONSTANT__")
    return ast.dump(tree, include_attributes=False), values, spans, problems


def validate_light_behavior(
    path: str,
    spec: Mapping[str, object],
    old_source: Optional[str],
    new_source: Optional[str],
    entry: Optional[Mapping[str, object]],
) -> list[str]:
    """Prove the diff stays inside the class's declarative/static rules."""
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
    if spec.get("kind") == "static-text":
        added_text = "\n".join(text for _, text in added).lower()
        for token in spec.get("forbidden_added", ()):  # type: ignore[union-attr]
            if token.lower() in added_text:
                problems.append(
                    f"{path}: added line carries disallowed token {token!r}"
                )
        return problems
    if spec.get("kind") != "declarative-python":
        return [f"{path}: unknown light class kind"]
    if old_source is None or new_source is None:
        return [
            f"{path}: verified pre/post commit blobs are missing; boundary unproven"
        ]
    allowed_names = list(spec["files"][path])  # type: ignore[index]
    try:
        old_dump, old_values, old_spans, old_problems = _declarative_ast_view(
            old_source, allowed_names
        )
        new_dump, new_values, new_spans, new_problems = _declarative_ast_view(
            new_source, allowed_names
        )
    except (SyntaxError, ValueError) as exc:
        return [f"{path}: unparsable Python blob ({exc.__class__.__name__})"]
    for problem in [*old_problems, *new_problems]:
        problems.append(f"{path}: {problem}")
    if old_dump != new_dump:
        problems.append(
            f"{path}: executable AST statements differ or symbol kinds changed "
            "outside the allowed declarative constants"
        )
    old_covered: set[int] = set()
    new_covered: set[int] = set()
    for start, end in old_spans.values():
        old_covered.update(range(start, end + 1))
    for start, end in new_spans.values():
        new_covered.update(range(start, end + 1))
    for lineno, _ in removed:
        if lineno not in old_covered:
            problems.append(
                f"{path}: removed line {lineno} is outside allowed declarative "
                "constant assignments"
            )
            break
    for lineno, _ in added:
        if lineno not in new_covered:
            problems.append(
                f"{path}: added line {lineno} is outside allowed declarative "
                "constant assignments"
            )
            break
    if old_values == new_values:
        problems.append(f"{path}: no declarative constant value changed")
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


def _resolve_existing_file(reference: object, root: Path) -> Optional[Path]:
    if not _is_meaningful_text(reference):
        return None
    text = str(reference).strip()
    if any(ord(ch) < 0x20 for ch in text):
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        path = strict_path(text)
        if path is None:
            return None
        candidate = root / path
    try:
        resolved = candidate.resolve()
        if not resolved.is_file() or resolved.stat().st_size == 0:
            return None
        return resolved
    except OSError:
        return None


def _file_exists_at_tip(path: str, *, tip: str, root: Path) -> bool:
    return git_source(path, tip, root) is not None


def _record_bound_to_tip(record: Mapping[str, object], tip: str) -> bool:
    value = record.get("tip", record.get("commit"))
    return isinstance(value, str) and value.strip() == tip


def _record_outcome_value(record: Mapping[str, object]) -> object:
    value = record.get("outcome")
    if value is None:
        value = record.get("status")
    return value


def _validate_supporting_artifact(
    role: str,
    record: Mapping[str, object],
    record_outcome: str,
    reference: object,
    *,
    expected_diff_id: str,
    expected_tip: str,
    root: Path,
    used_support_paths: dict[Path, str],
    record_paths: set[Path],
) -> tuple[Optional[Path], list[str]]:
    problems: list[str] = []
    resolved = _resolve_existing_file(reference, root)
    if resolved is None:
        return None, [
            f"{role}.reference must name an existing non-empty retained JSON/MD "
            "supporting artifact"
        ]
    if resolved.suffix.lower() not in (".json", ".md"):
        return None, [f"{role}: supporting artifact must be a .json or .md record"]
    if resolved in record_paths:
        return None, [f"{role}: supporting artifact cannot reuse an evidence record"]
    if resolved in used_support_paths:
        return None, [
            f"{role}: supporting artifact is reused from role "
            f"{used_support_paths[resolved]!r}; distinct artifacts are required"
        ]
    used_support_paths[resolved] = role
    if resolved.suffix.lower() == ".json":
        try:
            artifact = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return resolved, [f"{role}: supporting JSON artifact is not valid JSON"]
        if not isinstance(artifact, dict):
            return resolved, [f"{role}: supporting JSON artifact must be an object"]
        if artifact.get("role") != role:
            problems.append(f"{role}: supporting artifact role mismatch")
        if artifact.get("diff_id") != expected_diff_id:
            problems.append(
                f"{role}: supporting artifact is not bound to reviewed diff_id"
            )
        if not _record_bound_to_tip(artifact, expected_tip):
            problems.append(
                f"{role}: supporting artifact is not bound to reviewed tip commit"
            )
        artifact_outcome = _record_outcome_value(artifact)
        if (
            not isinstance(artifact_outcome, str)
            or artifact_outcome.strip().casefold() != record_outcome
        ):
            problems.append(
                f"{role}: supporting artifact outcome does not match record outcome"
            )
        if role == "full_regression_record" and artifact.get("binding") != expected_diff_id:
            problems.append(
                f"{role}: supporting artifact binding must equal reviewed diff_id"
            )
        if role == "review":
            author = artifact.get("author")
            reviewer = artifact.get("reviewer")
            if not _is_meaningful_text(author) or not _is_meaningful_text(reviewer):
                problems.append(
                    f"{role}: supporting review artifact needs author and reviewer"
                )
            elif str(author).strip().casefold() == str(reviewer).strip().casefold():
                problems.append(
                    f"{role}: supporting review artifact reviewer must differ from author"
                )
            elif (
                str(author).strip() != str(record.get("author", "")).strip()
                or str(reviewer).strip() != str(record.get("reviewer", "")).strip()
            ):
                problems.append(
                    f"{role}: supporting review artifact identities disagree with record"
                )
            verdict = artifact.get("verdict", artifact.get("outcome"))
            if not isinstance(verdict, str) or verdict.strip().casefold() != "approved":
                problems.append(
                    f"{role}: supporting review artifact verdict must be approved"
                )
        return resolved, problems
    # Markdown supporting report: non-empty and carries the bound markers.
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return resolved, [f"{role}: supporting Markdown artifact is unreadable"]
    if not text.strip():
        return resolved, [f"{role}: supporting Markdown artifact is empty"]
    lowered = text.casefold()
    if expected_diff_id not in text:
        problems.append(f"{role}: supporting Markdown artifact lacks reviewed diff_id")
    if expected_tip not in text:
        problems.append(f"{role}: supporting Markdown artifact lacks reviewed tip commit")
    if role.casefold() not in lowered:
        problems.append(f"{role}: supporting Markdown artifact lacks role marker")
    if record_outcome not in lowered:
        problems.append(f"{role}: supporting Markdown artifact lacks outcome marker")
    if role == "review":
        author = str(record.get("author", "")).strip()
        reviewer = str(record.get("reviewer", "")).strip()
        if author and author not in text:
            problems.append(f"{role}: supporting Markdown artifact lacks author identity")
        if reviewer and reviewer not in text:
            problems.append(
                f"{role}: supporting Markdown artifact lacks reviewer identity"
            )
        if "approved" not in lowered:
            problems.append(f"{role}: supporting Markdown artifact lacks approval")
    if role == "full_regression_record":
        if f"binding: {expected_diff_id}" not in text and expected_diff_id not in text:
            problems.append(
                f"{role}: supporting Markdown artifact lacks binding to diff_id"
            )
    return resolved, problems


def validate_light_evidence(
    evidence: Optional[Mapping[str, object]],
    *,
    expected_diff_id: str,
    expected_tip: str,
    changed_status: Mapping[str, str],
    tip: str,
    root: Path,
) -> tuple[dict, list[str], list[str]]:
    """Validate bound structured records, supporting artifacts and review."""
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

    diff_value = evidence.get("diff_id")
    if not _is_meaningful_text(diff_value):
        fail("diff_id", "diff_id is missing")
    elif str(diff_value).strip() != expected_diff_id:
        fail("diff_id", "diff_id does not match traceability.diff_identity")
    normalised["diff_id"] = (
        str(diff_value).strip() if _is_meaningful_text(diff_value) else ""
    )

    affected = evidence.get("affected_tests")
    tests: list[str] = []
    if not isinstance(affected, (list, tuple)) or not affected:
        fail("affected_tests", "affected_tests must be a non-empty list of pytest paths")
    else:
        for raw in affected:
            path = strict_path(str(raw))
            if path is None or not is_pytest_file(path):
                fail(
                    "affected_tests",
                    f"affected test {raw!r} is not an exact pytest path under tests/",
                )
                continue
            if changed_status.get(path) != "M":
                fail(
                    "affected_tests",
                    f"affected test {path} is not an existing modified ('M') file "
                    "in the complete base..tip diff",
                )
                continue
            if not _file_exists_at_tip(path, tip=tip, root=root):
                fail("affected_tests", f"affected test {path} does not exist at tip")
                continue
            tests.append(path)
    normalised["affected_tests"] = sorted(set(tests))

    record_paths: dict[str, tuple[Path, dict, str]] = {}
    used_record_paths: dict[Path, str] = {}
    # Phase 1: load every role record and prove distinct JSON record files.
    for role, allowed_outcomes in LIGHT_RECORD_ROLES.items():
        value = evidence.get(role)
        if not isinstance(value, Mapping):
            fail(role, f"{role} must reference a structured JSON record")
            normalised[role] = {}
            continue
        outcome = _record_outcome_value(value)
        if not isinstance(outcome, str) or outcome.strip().casefold() not in allowed_outcomes:
            fail(role, f"{role}.outcome must be one of {allowed_outcomes}")
            normalised[role] = {}
            continue
        outcome = outcome.strip().casefold()
        reference = value.get("reference")
        resolved = _resolve_existing_file(reference, root)
        if resolved is None or resolved.suffix.lower() != ".json":
            fail(
                role,
                f"{role}.reference must name an existing non-empty retained JSON record",
            )
            normalised[role] = {}
            continue
        if resolved in used_record_paths:
            fail(
                role,
                f"{role} record file is reused from role "
                f"{used_record_paths[resolved]!r}; distinct records are required",
            )
            normalised[role] = {}
            continue
        used_record_paths[resolved] = role
        try:
            record = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            fail(role, f"{role}.reference is not a readable JSON record")
            normalised[role] = {}
            continue
        if not isinstance(record, dict):
            fail(role, f"{role} record must be a JSON object")
            normalised[role] = {}
            continue
        if record.get("role") != role:
            fail(role, f"{role} record role does not match {role!r}")
        if record.get("diff_id") != expected_diff_id:
            fail(role, f"{role} record is not bound to this reviewed diff_id")
        if not _record_bound_to_tip(record, expected_tip):
            fail(role, f"{role} record is not bound to reviewed tip commit {expected_tip}")
        record_outcome = _record_outcome_value(record)
        if (
            not isinstance(record_outcome, str)
            or record_outcome.strip().casefold() not in allowed_outcomes
        ):
            fail(role, f"{role} record outcome must be one of {allowed_outcomes}")
        elif record_outcome.strip().casefold() != outcome:
            fail(role, f"{role} record outcome does not match evidence outcome")
        if role == "full_regression_record" and record.get("binding") != expected_diff_id:
            fail(
                role,
                "full-regression record binding must equal the reviewed diff_id "
                "for both recorded and deferred outcomes",
            )
        if role == "review":
            author = record.get("author")
            reviewer = record.get("reviewer")
            if not _is_meaningful_text(author) or not _is_meaningful_text(reviewer):
                fail(role, "review record needs meaningful author and reviewer")
            elif str(author).strip().casefold() == str(reviewer).strip().casefold():
                fail(role, "review record reviewer must be independent of author")
            if record.get("reviewed_diff_id") != expected_diff_id:
                fail(role, "review record must bind reviewed_diff_id to reviewed diff")
            reviewed_commit = record.get("reviewed_commit", record.get("reviewed_tip"))
            if not isinstance(reviewed_commit, str) or reviewed_commit.strip() != expected_tip:
                fail(role, "review record must bind reviewed_commit to reviewed tip")
        record_paths[role] = (resolved, record, outcome)

    # Phase 2: validate each referenced supporting artifact and distinctness.
    used_support_paths: dict[Path, str] = {}
    for role, allowed_outcomes in LIGHT_RECORD_ROLES.items():
        if role not in record_paths:
            continue
        resolved, record, outcome = record_paths[role]
        problems_before = len(problems)
        reference = record.get("reference")
        support_path, support_problems = _validate_supporting_artifact(
            role,
            record,
            outcome,
            reference,
            expected_diff_id=expected_diff_id,
            expected_tip=expected_tip,
            root=root,
            used_support_paths=used_support_paths,
            record_paths=set(used_record_paths),
        )
        for problem in support_problems:
            fail(role, problem)
        if support_problems:
            normalised[role] = {}
            continue
        if len(problems) != problems_before and role not in missing:
            fail(role, f"{role}: bound evidence validation failed")
        normalised[role] = {
            "reference": str(evidence[role].get("reference", "")).strip(),  # type: ignore[union-attr]
            "outcome": outcome,
            "supporting": str(support_path) if support_path else "",
        }

    review_record = record_paths.get("review", (None, None, None))[1]
    top_author = evidence.get("author")
    top_reviewer = evidence.get("reviewer")
    top_verdict = evidence.get("review_verdict")
    top_reviewed = evidence.get("reviewed_diff_id")
    if review_record is not None:
        rec_author = str(review_record.get("author", "")).strip()
        rec_reviewer = str(review_record.get("reviewer", "")).strip()
        if top_author is not None and (
            not _is_meaningful_text(top_author)
            or str(top_author).strip() != rec_author
        ):
            fail("review", "supplied author does not match review record")
        if top_reviewer is not None and (
            not _is_meaningful_text(top_reviewer)
            or str(top_reviewer).strip() != rec_reviewer
        ):
            fail("review", "supplied reviewer does not match review record")
        if top_verdict is not None and (
            not isinstance(top_verdict, str)
            or top_verdict.strip().casefold() != "approved"
        ):
            fail("review", "supplied review_verdict must be approved")
    elif top_author is not None or top_reviewer is not None or top_verdict is not None:
        fail("review", "review fields require a bound structured review record")
    if top_reviewed is not None and str(top_reviewed).strip() != expected_diff_id:
        fail("review", "reviewed_diff_id does not match traceability.diff_identity")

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
    raw_paths = list(changed_paths)
    paths = [normalise(p) or p for p in raw_paths]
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
        "risk_class": risk_class,
        "risk_tier": None,
        "classification_reasons": [],
    }
    if diff_digest is not None:
        traceability["diff_digest"] = diff_digest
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
            raw_paths=raw_paths,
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
    raw_paths: list[object],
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
    if not raw_paths:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode needs a bounded non-empty changed-path set; an empty "
                "or unknown scope cannot be proven low-risk. Prescribed mode: full."
            ),
            risk_tier="full",
        )

    strict_paths: list[str] = []
    for raw in raw_paths:
        if not isinstance(raw, str) or strict_path(raw) is None:
            return _refuse_light(
                plan,
                traceability,
                reason=(
                    f"{raw!r} is not an exact canonical repo-relative Git path "
                    "(whitespace/odd forms/unsafe shapes are refused). "
                    "Prescribed mode: full."
                ),
                risk_tier="full",
                offending_path=raw if isinstance(raw, str) else repr(raw),
            )
        strict_paths.append(raw)
    if len(strict_paths) != len(set(strict_paths)):
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "duplicate declared changed paths are ambiguous; Prescribed "
                "mode: full."
            ),
            risk_tier="full",
        )
    paths = strict_paths
    traceability["changed_paths"] = paths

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

    verified_base = resolve_commit(base, tree)
    verified_tip = resolve_commit(tip, tree)
    if (
        not verified_base
        or not verified_tip
        or verified_base == verified_tip
    ):
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires two distinct verified base and tip commit "
                "object proofs in the repository; fabricated, non-commit, equal "
                "or unresolved revisions are refused. Prescribed mode: full."
            ),
            risk_tier="full",
        )
    scope = git_light_scope(verified_base, verified_tip, tree)
    if scope is None:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires the complete unfiltered base..tip git object "
                "proof (ancestry, name-status scope and full diff digest); the "
                "verified repository query failed. Prescribed mode: full."
            ),
            risk_tier="full",
            missing_evidence=["diff_digest"],
        )

    scope_base = scope["base"]
    scope_tip = scope["tip"]
    scope_status = scope["changed_status"]
    scope_digest = scope["diff_digest"]
    scope_diff_text = scope["diff_text"]
    verified_identity = diff_identity(
        paths,
        base=scope_base,
        tip=scope_tip,
        changed_status=scope_status,
        diff_digest=scope_digest,
    )
    traceability.update(
        base=scope_base,
        tip=scope_tip,
        diff_digest=scope_digest,
        diff_identity=verified_identity,
    )

    if changed_status is not None and isinstance(changed_status, Mapping):
        supplied_status: dict[str, str] = {}
        for raw, code in changed_status.items():
            path = strict_path(str(raw))
            if path is None or not isinstance(code, str) or not code:
                return _refuse_light(
                    plan,
                    traceability,
                    reason=(
                        f"caller-supplied status entry {raw!r} is not an exact "
                        "verified diff entry. Prescribed mode: full."
                    ),
                    risk_tier="full",
                )
            supplied_status[path] = code
        if supplied_status != scope_status:
            return _refuse_light(
                plan,
                traceability,
                reason=(
                    "caller-supplied changed_status does not match the verified "
                    "complete base..tip Git scope. Prescribed mode: full."
                ),
                risk_tier="full",
            )
    elif changed_status is not None:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "caller-supplied changed_status is malformed. Prescribed mode: full."
            ),
            risk_tier="full",
        )
    if diff_digest is not None and diff_digest != scope_digest:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "caller-supplied diff digest does not match the verified complete "
                "base..tip diff. Prescribed mode: full."
            ),
            risk_tier="full",
            missing_evidence=["diff_digest"],
        )
    if diff_text is not None and diff_text != scope_diff_text:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "caller-supplied diff text does not match the verified complete "
                "base..tip diff. Prescribed mode: full."
            ),
            risk_tier="full",
            missing_evidence=["diff_digest"],
        )

    declared = set(paths)
    complete = set(scope_status)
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
        code = scope_status[path]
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

    parsed_diff = parse_unified_diff(scope_diff_text)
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
    reasons: list[str] = [f"declared low-risk class {risk_class}: {spec['what']}"]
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
        # Light mode exclusively reads verified commit blobs; caller-supplied
        # old_sources/new_sources overrides are ignored.
        old_source = git_source(path, scope_base, tree)
        new_source = git_source(path, scope_tip, tree)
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
                "light mode cannot prove the bounded side-effect-free behavior: "
                + "; ".join(behavior_problems)
                + ". Prescribed mode: full."
            ),
            risk_tier="full",
            behavior_problems=behavior_problems,
        )

    normalised_evidence, problems, missing = validate_light_evidence(
        evidence,
        expected_diff_id=verified_identity,
        expected_tip=scope_tip,
        changed_status=scope_status,
        tip=scope_tip,
        root=tree,
    )
    if problems:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires distinct retained JSON records bound to this "
                "diff_id for failure reproduction, smoke pass, approved review, "
                "available rollback and recorded/deferred full regression, plus "
                "affected modified pytest files: "
                + "; ".join(problems)
                + ". Prescribed mode: full."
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
        "smoke_record": normalised_evidence["smoke_verification"]["reference"],
        "rollback_ready": normalised_evidence["rollback_plan"]["outcome"],
        "rollback_record": normalised_evidence["rollback_plan"]["reference"],
        "review": normalised_evidence["review"],
        "full_regression_record": normalised_evidence["full_regression_record"],
        "full_regression_deferred": (
            normalised_evidence["full_regression_record"]["outcome"] == "deferred"
        ),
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
    traceability["scope"] = "complete verified base..tip git object diff"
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


def parse_name_status_z(raw: bytes) -> Optional[dict[str, str]]:
    """Parse `git diff --name-status -z`; NUL-terminated exact paths only."""
    if not raw or not raw.endswith(b"\0"):
        return None
    tokens = raw[:-1].split(b"\0")
    if not tokens or len(tokens) % 2:
        return None
    status: dict[str, str] = {}
    for index in range(0, len(tokens), 2):
        try:
            code = tokens[index].decode("utf-8")
            raw_path = tokens[index + 1].decode("utf-8")
        except UnicodeDecodeError:
            return None
        path = strict_path(raw_path)
        if not code or path is None or path in status:
            return None
        status[path] = code
    return status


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
        ["diff", "--name-status", "--no-renames", "-z", base_sha, tip_sha], root
    )
    if status_proc is None or status_proc.returncode:
        return None
    status = parse_name_status_z(status_proc.stdout)
    if status is None:
        return None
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
    parser.add_argument("--review-reference", default=None, metavar="PATH")
    parser.add_argument("--review-outcome", default=None, metavar="TEXT")
    parser.add_argument("--rollback-reference", default=None, metavar="PATH")
    parser.add_argument("--rollback-outcome", default=None, metavar="TEXT")
    parser.add_argument("--rollback-status", default=None, metavar="TEXT")
    parser.add_argument("--full-regression-reference", default=None, metavar="PATH")
    parser.add_argument("--full-regression-outcome", default=None, metavar="TEXT")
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
    effective_tip = args.tip or ("HEAD" if args.mode == "light" else git_head(root))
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
            "review": {
                "reference": args.review_reference,
                "outcome": args.review_outcome,
            },
            "smoke_verification": {
                "reference": args.smoke_reference,
                "outcome": args.smoke_outcome,
            },
            "rollback_plan": {
                "reference": args.rollback_reference,
                "outcome": (
                    args.rollback_outcome
                    if args.rollback_outcome is not None
                    else args.rollback_status
                ),
            },
            "full_regression_record": {
                "reference": args.full_regression_reference,
                "outcome": (
                    args.full_regression_outcome
                    if args.full_regression_outcome is not None
                    else args.full_regression_status
                ),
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
