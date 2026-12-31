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
opt-in and never inferred from ordinary code.  A change may take the ``light``
path only when the caller names one concrete low-risk class in
``LOW_RISK_CLASSES`` (provider-error-classification, presentational-ui-text, or
local-non-shared-state-edit), every changed path is a modification (git status
``M``) of an existing file inside that class's bounded allowlist or an auxiliary
existing pytest/Markdown file, the path count stays within ``MAX_LIGHT_PATHS``,
and the same-diff evidence is complete: ``diff_id`` equal to the plan's
``traceability.diff_identity``, a real reproduced failure->fix record,
affected regression test paths, an author and a different non-author reviewer,
short smoke/health verification, a rollback plan and a recorded full-regression
obligation.  The plan emits the explicit affected-tests job and carries merge
verification metadata (short smoke, rollback-ready, deferred full regression),
plus traceability (mode, base, tip, changed paths, diff identity, risk class,
classification reasons).  Emergency service recovery may set
``emergency_recovery``: it uses the same short gate, adds a post-recovery full
regression requirement, and if that regression is red the change is diagnosed
or rolled back.

High-risk changes -- State data writes, auth/security/permission, persistence
migrations, cross-project concurrency/scheduling, deployment mechanisms, or any
unknown/unbounded/scope-expanding diff (including added, deleted or renamed
files, such as a new test file) -- refuse the light mode by name and prescribe
the full strict gate.  ``merge``/``full`` remain the whole-tree python gate and
keep the existing real quiescence, owner, identity and resource protections
unchanged; existing targeted/merge/full behaviour and guards are untouched.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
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
        "paths": ("core/ai_router.py",),
        "what": (
            "Explicit provider/endpoint error classification only; no routing "
            "policy, retry, cooldown, auth or persistence change."
        ),
    },
    "presentational-ui-text": {
        "paths": (
            "web/src/views/*.svelte",
            "web/src/app.css",
            "web/src/lib/format.ts",
            "web/src/lib/i18n.svelte.ts",
            "web/index.html",
            "cli/tui/styles.tcss",
        ),
        "what": (
            "Presentational UI markup, copy, CSS or text formatting only; no "
            "shared-state, API, auth or persistence behaviour."
        ),
    },
    "local-non-shared-state-edit": {
        "paths": (
            "cli/tui/*.py",
            "cli/completer.py",
            "scripts/gate_modes.py",
            "web/src/lib/conversationDraft.ts",
            "web/src/lib/navigation.svelte.ts",
        ),
        "what": (
            "Local-only view/tool state that is not shared across projects, "
            "processes or persistence."
        ),
    },
}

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
    "author",
    "reviewer",
    "smoke_verification",
    "rollback_plan",
    "full_regression_record",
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
    """Read the pre-diff blob from git; None means the file did not exist."""
    proc = subprocess.run(
        ["git", "show", f"{base}:{path}"],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def has_git_diff(path: str, base: str, root: Path) -> bool:
    """Whether a product Python path really differs from the base ref."""
    proc = subprocess.run(
        ["git", "diff", "--quiet", base, "--", path],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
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
    proc = subprocess.run(
        ["git", "diff", "--name-status", "--no-renames", base, "--", *wanted],
        cwd=tree,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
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


def path_matches(path: str, pattern: str) -> bool:
    """Match a repo-relative POSIX path against a literal, glob or prefix."""
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(path, pattern)
    if pattern.endswith("/"):
        return path.startswith(pattern)
    return path == pattern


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
    """Stable identity of one diff: base, tip, paths, statuses and content digest.

    Evidence and review are tied to this value, so a plan, its evidence and the
    commit under review cannot drift onto another diff silently.
    """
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


def _non_empty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_light_evidence(
    evidence: Optional[Mapping[str, object]], *, expected_diff_id: str
) -> tuple[dict, list[str], list[str]]:
    """Check same-diff evidence, review independence and deferred obligations."""
    problems: list[str] = []
    missing: list[str] = []
    normalised: dict = {}
    source = evidence if isinstance(evidence, Mapping) else {}
    if evidence is None or not isinstance(evidence, Mapping):
        problems.append("evidence is required and must be a mapping")

    for key in LIGHT_EVIDENCE_KEYS:
        value = source.get(key)
        if key == "affected_tests":
            tests: list[str] = []
            if isinstance(value, (list, tuple)) and value:
                bad = False
                for raw in value:
                    path = normalise(str(raw))
                    if path is None or not is_pytest_file(path):
                        bad = True
                        continue
                    tests.append(path)
                if bad or not tests:
                    missing.append(key)
                    problems.append(
                        "affected_tests must list existing-style pytest files under "
                        "tests/ (explicit files, no deselection)"
                    )
                normalised[key] = sorted(set(tests))
            else:
                missing.append(key)
                problems.append(
                    "affected_tests must be a non-empty list of pytest paths"
                )
                normalised[key] = []
            continue

        if key == "diff_id":
            if not _non_empty_text(value):
                missing.append(key)
                problems.append("diff_id is missing")
            elif str(value).strip() != expected_diff_id:
                missing.append(key)
                problems.append(
                    "diff_id does not match this diff's traceability.diff_identity"
                )
            normalised[key] = str(value).strip() if _non_empty_text(value) else ""
            continue

        if not _non_empty_text(value):
            missing.append(key)
            problems.append(f"{key} is missing")
            normalised[key] = ""
        else:
            normalised[key] = str(value).strip()

    author = normalised.get("author", "")
    reviewer = normalised.get("reviewer", "")
    if author and reviewer and author.casefold() == reviewer.casefold():
        if "independent_review" not in missing:
            missing.append("independent_review")
        problems.append("reviewer must be independent of the author")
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
    unproven_paths: Iterable[str] = (),
    changed_status: Optional[Mapping[str, str]] = None,
    diff_digest: Optional[str] = None,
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
            base=base,
            tip=effective_tip,
            identity=identity,
            changed_status=changed_status,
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
    base: str,
    tip: str,
    identity: str,
    changed_status: Optional[Mapping[str, str]],
    risk_class: Optional[str],
    evidence: Optional[Mapping[str, object]],
    emergency_recovery: bool,
) -> dict:
    """Apply the conservative risk-tiered light rule; refuse to full by default."""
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

    if changed_status is None:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "changed paths have no git status proof; light mode accepts only "
                "existing-file modifications and refuses unproven scope. "
                "Prescribed mode: full."
            ),
            risk_tier="full",
        )

    status: dict[str, str] = {}
    for raw, code in changed_status.items():
        path = normalise(raw)
        if path is not None:
            status[path] = code
    for path in sorted(paths):
        code = status.get(path)
        if code != "M":
            return _refuse_light(
                plan,
                traceability,
                reason=(
                    f"{path} has status {code or 'missing'!r}; light mode accepts "
                    "only modifications ('M') of existing files. Additions, "
                    "deletions and renames (including a new test file) expand "
                    "scope. Prescribed mode: full."
                ),
                risk_tier="full",
                offending_path=path,
                offending_paths=[path],
            )

    patterns = LOW_RISK_CLASSES[risk_class]["paths"]
    reasons: list[str] = [
        f"declared low-risk class {risk_class}: "
        f"{LOW_RISK_CLASSES[risk_class]['what']}"
    ]
    in_class: list[str] = []
    out_of_class: list[str] = []
    for path in paths:
        if any(path_matches(path, pattern) for pattern in patterns):
            in_class.append(path)
            reasons.append(f"{path}: inside the bounded {risk_class} allowlist")
        elif is_pytest_file(path):
            reasons.append(
                f"{path}: existing modified pytest file; affected-tests regression"
            )
        elif path.lower().endswith(".md"):
            reasons.append(f"{path}: existing modified Markdown documentation")
        else:
            out_of_class.append(path)

    if out_of_class:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                f"{out_of_class[0]} is outside the declared low-risk class "
                f"{risk_class!r}; scope expansion is refused. Prescribed mode: full."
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

    normalised_evidence, problems, missing = validate_light_evidence(
        evidence, expected_diff_id=identity
    )
    if problems:
        return _refuse_light(
            plan,
            traceability,
            reason=(
                "light mode requires complete same-diff evidence, independent "
                "non-author review, short smoke/health verification, a rollback "
                "plan and a recorded full-regression obligation: "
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
        {path for path in paths if is_pytest_file(path)}
        | set(normalised_evidence["affected_tests"])
    )
    plan["allowed"] = True
    plan["risk_tier"] = "light"
    plan["classification_reasons"] = reasons
    plan["evidence"] = normalised_evidence
    plan["merge_verification"] = {
        "short_smoke": normalised_evidence["smoke_verification"],
        "rollback_ready": normalised_evidence["rollback_plan"],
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
    return plan


def git_head(root: Optional[Path] = None) -> str:
    """Resolve the checkout's HEAD sha for traceability; fall back to HEAD."""
    tree = Path(root) if root is not None else REPO_ROOT
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tree,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode:
        return "HEAD"
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    return text or "HEAD"


def git_diff_digest(
    paths: Iterable[str], base: str = "HEAD", root: Optional[Path] = None
) -> Optional[str]:
    """SHA-256 of the real unified diff for the named paths, or None."""
    tree = Path(root) if root is not None else REPO_ROOT
    wanted = [path for path in (normalise(p) for p in paths) if path]
    if not wanted:
        return None
    proc = subprocess.run(
        ["git", "diff", "--no-renames", base, "--", *wanted],
        cwd=tree,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode:
        return None
    return hashlib.sha256(proc.stdout).hexdigest()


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
        help="reviewed diff identity; must match traceability.diff_identity",
    )
    parser.add_argument("--failure-evidence", default=None, metavar="TEXT")
    parser.add_argument(
        "--affected-test",
        action="append",
        default=[],
        metavar="PATH",
        help="affected/regression pytest file for --mode light (repeatable)",
    )
    parser.add_argument("--author", default=None, metavar="NAME")
    parser.add_argument("--reviewer", default=None, metavar="NAME")
    parser.add_argument("--smoke", default=None, metavar="TEXT")
    parser.add_argument("--rollback", default=None, metavar="TEXT")
    parser.add_argument("--full-regression", default=None, metavar="TEXT")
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
        changed_status = changed_status_from_git(all_paths, args.base, root)
        diff_digest = git_diff_digest(all_paths, args.base, root)

    evidence: Optional[dict[str, object]] = None
    if args.mode == "light":
        evidence = {
            "diff_id": args.diff_id,
            "failure_reproduction": args.failure_evidence,
            "affected_tests": list(args.affected_test),
            "author": args.author,
            "reviewer": args.reviewer,
            "smoke_verification": args.smoke,
            "rollback_plan": args.rollback,
            "full_regression_record": args.full_regression,
        }

    plan = build_plan(
        args.mode,
        all_paths,
        root=root,
        base=args.base,
        tip=args.tip or git_head(root),
        old_sources=old_sources,
        unproven_paths=unproven,
        changed_status=changed_status,
        diff_digest=diff_digest,
        risk_class=args.risk_class,
        evidence=evidence,
        emergency_recovery=bool(args.emergency_recovery),
    )
    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
