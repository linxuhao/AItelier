"""Pin the gate composition: merge/full pay the tree once, targeted keeps the
whole-tree guards unless the diff is existing pytest test files."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "scripts" / "gate_modes.py"
_spec = importlib.util.spec_from_file_location("gate_modes", SPEC)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

DESELECTORS = {"-m", "--deselect", "--ignore", "--ignore-glob", "-k"}
EXISTING_TEST = "tests/unit/test_gate_modes_plan.py"
OTHER_EXISTING_TEST = "tests/unit/test_documented_gate_paths_exist.py"
TRUNCATION_GUARD = "tests/unit/test_truncation_is_not_a_formatting_mistake.py"
CATALOG_GUARD = "tests/unit/test_prose_corruption_catalog.py"


def has_deselectors(plan: dict) -> bool:
    """`-m` at index 1 is Python's module flag, not a pytest marker filter."""
    for entry in plan["jobs"]:
        argv = entry["argv"]
        if any(flag in DESELECTORS for flag in argv[2:]):
            return True
    return False


def job_names(plan: dict) -> list[str]:
    return [entry["name"] for entry in plan["jobs"]]


@pytest.mark.parametrize("mode", ["merge", "full"])
def test_merge_and_full_pay_the_tree_once(mode: str) -> None:
    plan = gate.build_plan(mode, ["core/ai_router.py"])
    assert plan["allowed"] is True
    assert job_names(plan) == ["python-tree"]
    assert plan["jobs"][0]["argv"] == ["python", "-m", "pytest", "tests"]
    assert not has_deselectors(plan)
    why = plan["jobs"][0]["why"]
    assert "tests/integration/test_driver_node_suite_runs.py" in why
    assert "tests/integration/test_web_suite_runs.py" in why
    assert "pytest.ini" in why


def test_merge_names_no_separate_js_job() -> None:
    plan = gate.build_plan("merge", ["core/ai_router.py"])
    assert job_names(plan) == ["python-tree"], "the JS suites are inside pytest tests"
    assert {name for name in job_names(plan)} & {"driver-node-suite", "web-vitest-suite"} == set()


def test_existing_test_edit_omits_the_whole_tree_guards() -> None:
    plan = gate.build_plan(
        "targeted", [EXISTING_TEST], changed_status={EXISTING_TEST: "M"}
    )
    assert plan["allowed"] is True, plan
    assert job_names(plan) == ["affected-tests"]
    assert plan["jobs"][0]["argv"][-1] == EXISTING_TEST
    assert not has_deselectors(plan)


def test_two_existing_test_edits_omit_the_guards() -> None:
    changed = [EXISTING_TEST, OTHER_EXISTING_TEST]
    plan = gate.build_plan(
        "targeted", changed, changed_status={path: "M" for path in changed}
    )
    assert plan["allowed"] is True, plan
    assert job_names(plan) == ["affected-tests"]
    argv = plan["jobs"][0]["argv"]
    assert argv[-2:] == sorted(changed)
    assert not has_deselectors(plan)


@pytest.mark.parametrize(
    ("changed", "changed_status"),
    [
        pytest.param([EXISTING_TEST], {EXISTING_TEST: "A"}, id="added-file"),
        pytest.param([EXISTING_TEST], {EXISTING_TEST: "D"}, id="deleted-file"),
        pytest.param([EXISTING_TEST], {EXISTING_TEST: "R100"}, id="renamed-file"),
        pytest.param([TRUNCATION_GUARD], {TRUNCATION_GUARD: "M"}, id="guard-module-edit"),
        pytest.param([CATALOG_GUARD], {CATALOG_GUARD: "M"}, id="second-guard-module-edit"),
        pytest.param(["tests/README.md"], {"tests/README.md": "M"}, id="markdown-edit"),
        pytest.param(
            ["docs/gate-modes.md"], {"docs/gate-modes.md": "M"}, id="docs-edit"
        ),
        pytest.param([EXISTING_TEST], {}, id="status-missing-for-changed-path"),
        pytest.param([EXISTING_TEST], None, id="no-status-injected"),
    ],
)
def test_guard_triggers_keep_the_whole_tree_guards(
    changed: list[str], changed_status: dict[str, str] | None
) -> None:
    plan = gate.build_plan("targeted", changed, changed_status=changed_status)
    assert plan["allowed"] is True, plan
    assert "whole-tree-guards" in job_names(plan), plan
    guards = next(j for j in plan["jobs"] if j["name"] == "whole-tree-guards")
    assert guards["argv"][-2:] == gate.WHOLE_TREE_GUARDS
    assert not has_deselectors(plan)


def test_guards_stay_when_the_status_does_not_cover_every_changed_path() -> None:
    changed = [EXISTING_TEST, OTHER_EXISTING_TEST]
    plan = gate.build_plan("targeted", changed, changed_status={EXISTING_TEST: "M"})
    assert "whole-tree-guards" in job_names(plan), (
        "a changed pytest file with no positive git status is not proven"
    )


def test_docs_only_diff_keeps_only_the_guards() -> None:
    plan = gate.build_plan("targeted", ["tests/README.md"], changed_status={"tests/README.md": "M"})
    assert plan["allowed"] is True
    assert job_names(plan) == ["whole-tree-guards"]


def test_product_python_change_refuses_targeted_by_name() -> None:
    old = "x = 1\n"
    plan = gate.build_plan(
        "targeted",
        ["core/ai_router.py", EXISTING_TEST],
        old_sources={"core/ai_router.py": old},
    )
    assert plan["allowed"] is False
    assert plan["offending_path"] == "core/ai_router.py"
    assert plan["offending_paths"] == ["core/ai_router.py"]
    assert "core/ai_router.py" in plan["reason"]
    assert plan["prescribed_mode"] == "merge"
    assert plan["jobs"] == []


def test_comment_and_docstring_only_python_is_targeted(tmp_path: Path) -> None:
    path = "core/comment_only.py"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text('"""new prose"""\n# new comment\nx = 1\n', encoding="utf-8")
    old = '"""old prose"""\n# old comment\nx = 1\n'
    plan = gate.build_plan("targeted", [path], root=tmp_path, old_sources={path: old})
    assert plan["allowed"] is True, plan
    assert job_names(plan) == ["whole-tree-guards"]


def test_executable_python_change_refuses_targeted(tmp_path: Path) -> None:
    path = "core/behaviour.py"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text("x = 2\n", encoding="utf-8")
    plan = gate.build_plan(
        "targeted", [path], root=tmp_path, old_sources={path: "x = 1\n"}
    )
    assert plan["allowed"] is False
    assert plan["offending_path"] == path
    assert plan["prescribed_mode"] == "merge"


def cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SPEC), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_prints_one_python_tree_job_and_runs_nothing() -> None:
    proc = cli("--mode", "merge", "--changed", "core/ai_router.py")
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is True
    assert [entry["name"] for entry in plan["jobs"]] == ["python-tree"]
    assert plan["jobs"][0]["argv"] == ["python", "-m", "pytest", "tests"]


def test_cli_rejects_run_with_exit_code_2() -> None:
    proc = cli("--mode", "merge", "--run")
    assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
    assert "unrecognized arguments: --run" in proc.stderr
    assert proc.stdout == ""

# ── Risk-tiered light gate ────────────────────────────────────────────────

import hashlib

QUOTA_PATH = "core/llm_quota.py"
AI_ROUTER_PATH = "core/ai_router.py"
UI_PATH = "web/src/app.css"
LOCAL_TEXT_PATH = "cli/tui/styles.tcss"
LOCAL_CODE_PATH = "cli/completer.py"
DOC_PATH = "docs/release-checks.md"
TEMPLATE_PATH = "templates/agent_prompt.md"

QUOTA_OLD = (
    "import re\n"
    "_SPEND_LIMIT_RE = re.compile(\"old pattern\")\n"
    "def is_quota_exhausted(err):\n"
    "    return False\n"
)
QUOTA_NEW = (
    "import re\n"
    "_SPEND_LIMIT_RE = re.compile(\"new pattern\", re.IGNORECASE)\n"
    "def is_quota_exhausted(err):\n"
    "    return False\n"
)
QUOTA_LITERAL_OLD = "_QUOTA_RESET_IN_RE = \"old-reset\"\n"
QUOTA_LITERAL_NEW = "_QUOTA_RESET_IN_RE = \"new-reset\"\n"
TEST_OLD = "def test_old():\n    assert 1\n"
TEST_NEW = "def test_new():\n    assert 2\n"

LIGHT_ROLES = (
    "failure_reproduction",
    "smoke_verification",
    "review",
    "rollback_plan",
    "full_regression_record",
)
ROLE_DEFAULT_OUTCOMES = {
    "failure_reproduction": "reproduced_before_fix",
    "smoke_verification": "passed",
    "review": "approved",
    "rollback_plan": "available",
    "full_regression_record": "deferred",
}


def independent_digest(diff_text: str) -> str:
    return hashlib.sha256(diff_text.encode("utf-8")).hexdigest()


def independent_identity(
    base: str,
    tip: str,
    changed_paths: list[str],
    changed_status: dict[str, str],
    diff_digest: str,
) -> str:
    paths = sorted(set(changed_paths))
    status = {path: changed_status[path] for path in paths}
    payload = {
        "base": base,
        "tip": tip,
        "changed_paths": paths,
        "changed_status": status,
        "diff_digest": diff_digest,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


def make_repo(
    path: Path,
    base_files: dict[str, str],
    tip_changes: dict[str, str | None],
) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test")
    for rel, content in base_files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    base_sha = _git(path, "rev-parse", "HEAD").stdout.strip()
    for rel, content in tip_changes.items():
        target = path / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "tip")
    tip_sha = _git(path, "rev-parse", "HEAD").stdout.strip()
    status: dict[str, str] = {}
    for rel, content in tip_changes.items():
        if content is None:
            status[rel] = "D"
        elif rel in base_files:
            status[rel] = "M"
        else:
            status[rel] = "A"
    diff_text = _git(
        path,
        "diff",
        "--binary",
        "--full-index",
        "--no-renames",
        "--unified=0",
        base_sha,
        tip_sha,
    ).stdout
    digest = independent_digest(diff_text)
    identity = independent_identity(
        base_sha, tip_sha, sorted(status), status, digest
    )
    return {
        "repo": path,
        "base": base_sha,
        "tip": tip_sha,
        "changed_paths": sorted(status),
        "changed_status": status,
        "diff_text": diff_text,
        "diff_digest": digest,
        "identity": identity,
    }


@pytest.fixture(scope="module")
def light_scopes(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict]:
    root = tmp_path_factory.mktemp("light-repos")
    return {
        "provider": make_repo(
            root / "provider",
            {QUOTA_PATH: QUOTA_OLD, EXISTING_TEST: TEST_OLD},
            {QUOTA_PATH: QUOTA_NEW, EXISTING_TEST: TEST_NEW},
        ),
        "provider_literal": make_repo(
            root / "provider_literal",
            {QUOTA_PATH: QUOTA_LITERAL_OLD, EXISTING_TEST: TEST_OLD},
            {QUOTA_PATH: QUOTA_LITERAL_NEW, EXISTING_TEST: TEST_NEW},
        ),
        "ui": make_repo(
            root / "ui",
            {UI_PATH: "a { color: black; }\n", EXISTING_TEST: TEST_OLD},
            {UI_PATH: "a { color: white; }\n", EXISTING_TEST: TEST_NEW},
        ),
        "local_text": make_repo(
            root / "local_text",
            {LOCAL_TEXT_PATH: "Screen { color: black; }\n", EXISTING_TEST: TEST_OLD},
            {LOCAL_TEXT_PATH: "Screen { color: white; }\n", EXISTING_TEST: TEST_NEW},
        ),
    }


def make_evidence(
    tmp_path: Path,
    scope: dict,
    *,
    role_outcomes: dict[str, str] | None = None,
    record_overrides: dict[str, dict] | None = None,
    support_overrides: dict[str, dict] | None = None,
    record_refs: dict[str, str] | None = None,
    support_refs: dict[str, str] | None = None,
    raw_records: dict[str, str] | None = None,
    raw_supports: dict[str, str] | None = None,
    reuse_record: dict[str, str] | None = None,
    reuse_support: dict[str, str] | None = None,
    review_md: bool = True,
) -> tuple[dict, dict[str, Path], dict[str, Path]]:
    identity = scope["identity"]
    tip = scope["tip"]
    role_outcomes = role_outcomes or {}
    record_overrides = record_overrides or {}
    support_overrides = support_overrides or {}
    record_refs = record_refs or {}
    support_refs = support_refs or {}
    raw_records = raw_records or {}
    raw_supports = raw_supports or {}
    reuse_record = reuse_record or {}
    reuse_support = reuse_support or {}
    tmp_path.mkdir(parents=True, exist_ok=True)
    outcomes = {**ROLE_DEFAULT_OUTCOMES, **role_outcomes}
    record_paths: dict[str, Path] = {}
    support_paths: dict[str, Path] = {}

    def build_support(role: str, path: Path) -> None:
        outcome = outcomes[role]
        if role == "review" and review_md:
            text = (
                f"# Independent review report\n\n"
                f"role: review\n"
                f"diff_id: {identity}\n"
                f"tip: {tip}\n"
                f"outcome: {outcome}\n"
                f"verdict: approved\n"
                f"author: maker-a\n"
                f"reviewer: reviewer-b\n"
            )
            path.write_text(text, encoding="utf-8")
            return
        artifact = {
            "role": role,
            "diff_id": identity,
            "tip": tip,
            "outcome": outcome,
            "reference": f"retained/{role}",
        }
        if role == "review":
            artifact.update(
                {"author": "maker-a", "reviewer": "reviewer-b", "verdict": "approved"}
            )
        if role == "full_regression_record":
            artifact["binding"] = identity
        artifact.update(support_overrides.get(role, {}))
        path.write_text(json.dumps(artifact), encoding="utf-8")

    for role in LIGHT_ROLES:
        suffix = ".md" if role == "review" and review_md else ".json"
        support_path = tmp_path / f"support-{role}{suffix}"
        if role in reuse_support:
            support_paths[role] = support_paths[reuse_support[role]]
        else:
            if role in raw_supports:
                support_path.write_text(raw_supports[role], encoding="utf-8")
            else:
                build_support(role, support_path)
            support_paths[role] = support_path
        record_path = tmp_path / f"record-{role}.json"
        if role in reuse_record:
            record_paths[role] = record_paths[reuse_record[role]]
            continue
        if role in raw_records:
            record_path.write_text(raw_records[role], encoding="utf-8")
        else:
            record = {
                "role": role,
                "diff_id": identity,
                "tip": tip,
                "outcome": outcomes[role],
                "reference": str(support_paths[role]),
            }
            if role == "review":
                record.update(
                    {
                        "author": "maker-a",
                        "reviewer": "reviewer-b",
                        "reviewed_diff_id": identity,
                        "reviewed_commit": tip,
                    }
                )
            if role == "full_regression_record":
                record["binding"] = identity
            record.update(record_overrides.get(role, {}))
            record_path.write_text(json.dumps(record), encoding="utf-8")
        record_paths[role] = record_path

    def entry(role: str) -> dict:
        ref = record_refs.get(role, str(record_paths[role]))
        return {"reference": ref, "outcome": outcomes[role]}

    evidence = {
        "diff_id": identity,
        "failure_reproduction": entry("failure_reproduction"),
        "affected_tests": [EXISTING_TEST],
        "review": entry("review"),
        "smoke_verification": entry("smoke_verification"),
        "rollback_plan": entry("rollback_plan"),
        "full_regression_record": entry("full_regression_record"),
    }
    for role, ref in support_refs.items():
        if role in record_paths and (tmp_path / f"record-{role}.json").is_file():
            # Rewrite the role record to point at the requested support path.
            rec = json.loads(record_paths[role].read_text(encoding="utf-8"))
            rec["reference"] = ref
            record_paths[role].write_text(json.dumps(rec), encoding="utf-8")
    return evidence, record_paths, support_paths


def build_light(
    scope: dict,
    changed_paths: list[str] | None = None,
    *,
    risk_class: str,
    tmp_path: Path | None = None,
    evidence: dict | None = None,
    **kwargs: object,
) -> dict:
    changed = changed_paths if changed_paths is not None else scope["changed_paths"]
    if evidence is None:
        assert tmp_path is not None
        evidence, _, _ = make_evidence(tmp_path, scope)
    return gate.build_plan(
        "light",
        changed,
        root=scope["repo"],
        base=kwargs.pop("base", scope["base"]),
        tip=kwargs.pop("tip", scope["tip"]),
        risk_class=risk_class,
        evidence=evidence,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("scope_name", "risk_class"),
    [
        pytest.param("provider", "provider-error-classification", id="provider-regex-const"),
        pytest.param(
            "provider_literal",
            "provider-error-classification",
            id="provider-literal-const",
        ),
        pytest.param("ui", "presentational-ui-text", id="presentational-css"),
        pytest.param("local_text", "local-non-shared-state-edit", id="local-static-text"),
    ],
)
def test_light_accepts_only_declarative_or_static_low_risk_edits(
    light_scopes: dict[str, dict], scope_name: str, risk_class: str, tmp_path: Path
) -> None:
    scope = light_scopes[scope_name]
    evidence, records, supports = make_evidence(tmp_path, scope)
    assert len(set(records.values())) == len(LIGHT_ROLES)
    assert len(set(supports.values())) == len(LIGHT_ROLES)
    assert all(path.is_file() and path.stat().st_size > 0 for path in supports.values())
    plan = build_light(scope, risk_class=risk_class, evidence=evidence)
    assert plan["allowed"] is True, plan
    assert plan["risk_tier"] == "light"
    assert plan["risk_class"] == risk_class
    trace = plan["traceability"]
    assert trace["base"] == scope["base"]
    assert trace["tip"] == scope["tip"]
    assert trace["diff_digest"] == scope["diff_digest"]
    assert trace["diff_identity"] == scope["identity"]
    assert "complete verified" in trace["scope"]
    assert job_names(plan) == ["affected-tests"]
    assert plan["jobs"][0]["argv"][-1] == EXISTING_TEST
    assert not has_deselectors(plan)
    assert plan["merge_verification"]["short_smoke"] == "passed"
    assert plan["merge_verification"]["rollback_ready"] == "available"
    assert plan["merge_verification"]["full_regression_deferred"] is True


def test_light_accepts_json_review_supporting_artifact(tmp_path: Path) -> None:
    scope = make_repo(
        tmp_path / "json_review_repo",
        {UI_PATH: "a { color: black; }\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "a { color: white; }\n", EXISTING_TEST: TEST_NEW},
    )
    evidence, records, supports = make_evidence(
        tmp_path / "ev", scope, review_md=False
    )
    assert supports["review"].suffix == ".json"
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is True, plan


def test_light_accepts_recorded_full_regression_with_correct_binding(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, _, _ = make_evidence(
        tmp_path, scope, role_outcomes={"full_regression_record": "recorded"}
    )
    plan = build_light(scope, risk_class="presentational-ui-text", evidence=evidence)
    assert plan["allowed"] is True, plan
    assert plan["merge_verification"]["full_regression_deferred"] is False


def test_light_allows_non_executable_doc_auxiliary_but_not_templates(
    tmp_path: Path,
) -> None:
    scope = make_repo(
        tmp_path / "docs_repo",
        {UI_PATH: "a { color: black; }\n", DOC_PATH: "old\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "a { color: white; }\n", DOC_PATH: "new\n", EXISTING_TEST: TEST_NEW},
    )
    evidence, _, _ = make_evidence(tmp_path / "ev", scope)
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is True, plan
    assert DOC_PATH not in plan["jobs"][0]["argv"]

    template_scope = make_repo(
        tmp_path / "template_repo",
        {UI_PATH: "a { color: black; }\n", TEMPLATE_PATH: "old\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "a { color: white; }\n", TEMPLATE_PATH: "new\n", EXISTING_TEST: TEST_NEW},
    )
    evidence, _, _ = make_evidence(tmp_path / "ev2", template_scope)
    refused = build_light(
        template_scope,
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert refused["allowed"] is False
    assert TEMPLATE_PATH in refused["reason"]
    assert refused["prescribed_mode"] == "full"


def test_light_glob_matching_is_path_component_safe() -> None:
    assert gate.path_matches("docs/guide.md", "docs/*.md") is True
    assert gate.path_matches("docs/nested/guide.md", "docs/*.md") is False
    assert gate.path_matches("docs/../docs/guide.md", "docs/*.md") is False
    assert gate.path_matches("web/src/app.css/evil", "web/src/*.css") is False
    assert gate.path_matches("docker/sub/file", "docker/**") is True
    assert gate.path_matches("dockerfile", "docker/**") is False


def test_strict_path_rejects_whitespace_quotes_and_ambiguous_forms() -> None:
    assert gate.strict_path("tests/unit/test_gate_modes_plan.py") == EXISTING_TEST
    for bad in (
        " tests/unit/test_gate_modes_plan.py",
        "tests/unit/test_gate_modes_plan.py ",
        '"tests/unit/test_gate_modes_plan.py"',
        "tests//unit/test_gate_modes_plan.py",
        "tests/./unit/test_gate_modes_plan.py",
        "tests/../unit/test_gate_modes_plan.py",
        "tests/unit/bad\nname.py",
        "tests/unit/back\\slash.py",
        "/absolute.py",
    ):
        assert gate.strict_path(bad) is None, bad


def test_parse_name_status_z_requires_final_nul_and_exact_unique_paths() -> None:
    assert gate.parse_name_status_z(b"M\0tests/unit/test_gate_modes_plan.py\0") == {
        EXISTING_TEST: "M"
    }
    for bad in (
        b"M\0tests/unit/test_gate_modes_plan.py",  # missing final NUL
        b"",
        b"M\0a\0A",
        b"M\0 tests/unit/test_gate_modes_plan.py\0",
        b"M\0tests/unit/test_gate_modes_plan.py\0M\0tests/unit/test_gate_modes_plan.py\0",
    ):
        assert gate.parse_name_status_z(bad) is None, bad


def test_leading_space_added_test_cannot_collapse_into_modified_test(
    tmp_path: Path,
) -> None:
    leading = " tests/unit/test_gate_modes_plan.py"
    scope = make_repo(
        tmp_path / "space_repo",
        {UI_PATH: "a { color: black; }\n", EXISTING_TEST: TEST_OLD},
        {
            UI_PATH: "a { color: white; }\n",
            EXISTING_TEST: TEST_NEW,
            leading: "def test_added():\n    pass\n",
        },
    )
    evidence, _, _ = make_evidence(tmp_path / "ev", scope)
    plan = build_light(
        scope,
        changed_paths=[UI_PATH, EXISTING_TEST, leading],
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert plan["allowed"] is False
    assert plan["prescribed_mode"] == "full"
    ordinary_only = build_light(
        scope,
        changed_paths=[UI_PATH, EXISTING_TEST],
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert ordinary_only["allowed"] is False
    assert ordinary_only["prescribed_mode"] == "full"


def test_light_refuses_nested_doc_agents_and_state_writing_ui(tmp_path: Path) -> None:
    for index, extra in enumerate(
        ("docs/nested/guide.md", "AGENTS.md", "web/src/views/NewStateProject.svelte")
    ):
        scope = make_repo(
            tmp_path / f"extra_{index}",
            {UI_PATH: "a { color: black; }\n", extra: "old\n", EXISTING_TEST: TEST_OLD},
            {UI_PATH: "a { color: white; }\n", extra: "new\n", EXISTING_TEST: TEST_NEW},
        )
        evidence, _, _ = make_evidence(tmp_path / f"ev_{index}", scope)
        plan = build_light(
            scope, risk_class="presentational-ui-text", evidence=evidence
        )
        assert plan["allowed"] is False, (extra, plan)
        assert extra in plan["reason"]
        assert plan["prescribed_mode"] == "full"


@pytest.mark.parametrize(
    "mutated",
    [
        pytest.param(
            QUOTA_NEW.replace("    return False\n", "    return True\n"),
            id="function-body-edit",
        ),
        pytest.param(
            QUOTA_OLD.replace(
                '_SPEND_LIMIT_RE = re.compile("old pattern")',
                '_SPEND_LIMIT_RE = re.compile("new pattern"); re.purge()',
            ),
            id="semicolon-extra-statement",
        ),
        pytest.param(
            QUOTA_OLD.replace(
                '_SPEND_LIMIT_RE = re.compile("old pattern")',
                '_SPEND_LIMIT_RE = re.compile("new pattern"); import os',
            ),
            id="semicolon-import",
        ),
        pytest.param(
            "import re\n_SPEND_LIMIT_RE = reset_endpoint_cooldowns()\n"
            "def is_quota_exhausted(err):\n    return False\n",
            id="rhs-reset-call",
        ),
        pytest.param(
            "import re\n_SPEND_LIMIT_RE = os.replace('a', 'b')\n"
            "def is_quota_exhausted(err):\n    return False\n",
            id="rhs-os-replace-call",
        ),
        pytest.param(
            "import re\n_SPEND_LIMIT_RE = re.compile(dynamic)\n"
            "def is_quota_exhausted(err):\n    return False\n",
            id="rhs-nonliteral-regex",
        ),
        pytest.param(
            "import re\n_SPEND_LIMIT_RE = re.compile(\"new\")\n"
            "is_quota_exhausted = \"replaced\"\n",
            id="function-replaced-by-assignment",
        ),
        pytest.param(
            "import os\n_SPEND_LIMIT_RE = re.compile(\"new\")\n"
            "def is_quota_exhausted(err):\n    return False\n",
            id="extra-import-statement",
        ),
    ],
)
def test_light_refuses_executable_or_non_declarative_edits_in_allowed_python(
    tmp_path: Path, mutated: str
) -> None:
    scope = make_repo(
        tmp_path / "mutated_quota",
        {QUOTA_PATH: QUOTA_OLD, EXISTING_TEST: TEST_OLD},
        {QUOTA_PATH: mutated, EXISTING_TEST: TEST_NEW},
    )
    evidence, _, _ = make_evidence(tmp_path / "ev", scope)
    plan = build_light(
        scope, risk_class="provider-error-classification", evidence=evidence
    )
    assert plan["allowed"] is False, plan
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_ai_router_and_local_python_code_edits(tmp_path: Path) -> None:
    for index, (path, old, new, risk_class) in enumerate(
        (
            (
                AI_ROUTER_PATH,
                "def _is_spent_credit(err):\n    return reset_endpoint_cooldowns()\n",
                "def _is_spent_credit(err):\n    return False\n",
                "provider-error-classification",
            ),
            (
                LOCAL_CODE_PATH,
                "def _get_bottom_toolbar():\n    flash_state.clear()\n    return 'x'\n",
                "def _get_bottom_toolbar():\n    return 'x'\n",
                "local-non-shared-state-edit",
            ),
        )
    ):
        scope = make_repo(
            tmp_path / f"code_{index}",
            {path: old, EXISTING_TEST: TEST_OLD},
            {path: new, EXISTING_TEST: TEST_NEW},
        )
        evidence, _, _ = make_evidence(tmp_path / f"ev_{index}", scope)
        plan = build_light(scope, risk_class=risk_class, evidence=evidence)
        assert plan["allowed"] is False, (path, plan)
        assert path in plan["reason"]
        assert "outside the declared low-risk class" in plan["reason"]


def test_light_refuses_forbidden_added_css_tokens(tmp_path: Path) -> None:
    scope = make_repo(
        tmp_path / "css_repo",
        {UI_PATH: "a { color: black; }\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "@import url(evil.css);\n", EXISTING_TEST: TEST_NEW},
    )
    evidence, _, _ = make_evidence(tmp_path / "ev", scope)
    plan = build_light(scope, risk_class="presentational-ui-text", evidence=evidence)
    assert plan["allowed"] is False
    assert "disallowed token" in plan["reason"]


def test_light_ignores_caller_source_overrides_and_uses_commit_blobs(
    tmp_path: Path,
) -> None:
    # Real tip appends an executable statement on the allowed constant's line;
    # fake old/new blobs omit it, so using overrides would accept.
    malformed = QUOTA_OLD.replace(
        '_SPEND_LIMIT_RE = re.compile("old pattern")',
        '_SPEND_LIMIT_RE = re.compile("new pattern"); re.purge()',
    )
    scope = make_repo(
        tmp_path / "override_repo",
        {QUOTA_PATH: QUOTA_OLD, EXISTING_TEST: TEST_OLD},
        {QUOTA_PATH: malformed, EXISTING_TEST: TEST_NEW},
    )
    evidence, _, _ = make_evidence(tmp_path / "ev", scope)
    plan = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        old_sources={QUOTA_PATH: QUOTA_OLD, EXISTING_TEST: TEST_OLD},
        new_sources={
            QUOTA_PATH: QUOTA_OLD.replace(
                '"old pattern"', '"new pattern"'
            ),
            EXISTING_TEST: TEST_NEW,
        },
        risk_class="provider-error-classification",
        evidence=evidence,
    )
    assert plan["allowed"] is False, plan
    assert "AST statements differ" in plan["reason"]


def test_light_refuses_fabricated_revisions_and_inconsistent_scope(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, _, _ = make_evidence(tmp_path, scope)
    fabricated = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base="a" * 40,
        tip="b" * 40,
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert fabricated["allowed"] is False
    assert "verified base and tip commit object proofs" in fabricated["reason"]

    bad_status = {path: "M" for path in scope["changed_paths"]}
    bad_status[UI_PATH] = "A"
    inconsistent = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        changed_status=bad_status,
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert inconsistent["allowed"] is False
    assert "does not match the verified complete base..tip Git scope" in inconsistent["reason"]

    bad_digest = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        diff_digest="0" * 64,
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert bad_digest["allowed"] is False
    assert "diff digest does not match" in bad_digest["reason"]

    bad_text = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        diff_text="not the verified diff",
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert bad_text["allowed"] is False
    assert "diff text does not match" in bad_text["reason"]


@pytest.mark.parametrize(
    ("category", "path"),
    [
        pytest.param("state-data-writes", "core/state_service.py", id="state-writes"),
        pytest.param("auth-security-permission", "core/cf_access.py", id="auth-security"),
        pytest.param(
            "persistence-migrations",
            "core/state_schema_migration.py",
            id="persistence-migrations",
        ),
        pytest.param(
            "cross-project-concurrency-scheduling",
            "core/scheduler.py",
            id="cross-project-concurrency",
        ),
        pytest.param("deployment-mechanisms", "docker-compose.yml", id="deployment"),
    ],
)
def test_light_refuses_each_high_risk_category_to_full_gate(
    tmp_path: Path, category: str, path: str
) -> None:
    scope = make_repo(tmp_path / "high_repo", {path: "old\n"}, {path: "new\n"})
    plan = gate.build_plan(
        "light",
        [path],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="local-non-shared-state-edit",
        evidence={},
    )
    assert plan["allowed"] is False, plan
    assert plan["risk_tier"] == "high"
    assert category in plan["high_risk_categories"]
    assert category in plan["reason"]
    for word in ("quiescence", "owner", "identity", "resource"):
        assert word in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_unknown_and_missing_low_risk_classes(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, _, _ = make_evidence(tmp_path, scope)
    missing = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        evidence=evidence,
    )
    assert missing["allowed"] is False
    assert "ordinary code is never automatically low-risk" in missing["reason"]
    assert missing["prescribed_mode"] == "full"

    unknown = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="ordinary-bugfix",
        evidence=evidence,
    )
    assert unknown["allowed"] is False
    assert "unknown low-risk class" in unknown["reason"]
    assert "local-non-shared-state-edit" in unknown["known_low_risk_classes"]


def test_light_refuses_unbounded_scope_by_path_count(tmp_path: Path) -> None:
    base_files = {f"docs/doc{i}.md": "old\n" for i in range(9)}
    tip_changes = {f"docs/doc{i}.md": "new\n" for i in range(9)}
    scope = make_repo(tmp_path / "many", base_files, tip_changes)
    evidence, _, _ = make_evidence(tmp_path / "ev", scope)
    plan = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert plan["allowed"] is False
    assert "unbounded" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_empty_unsafe_and_duplicate_declared_paths(
    light_scopes: dict[str, dict],
) -> None:
    scope = light_scopes["ui"]
    empty = gate.build_plan(
        "light", [], root=scope["repo"], base=scope["base"], tip=scope["tip"],
        risk_class="presentational-ui-text", evidence={},
    )
    assert empty["allowed"] is False
    unsafe = gate.build_plan(
        "light",
        ["../outside.py"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="presentational-ui-text",
        evidence={},
    )
    assert unsafe["allowed"] is False
    assert "canonical repo-relative Git path" in unsafe["reason"]
    duplicate = gate.build_plan(
        "light",
        [UI_PATH, UI_PATH],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="presentational-ui-text",
        evidence={},
    )
    assert duplicate["allowed"] is False
    assert "duplicate declared changed paths" in duplicate["reason"]


def test_light_refuses_omitted_extra_and_added_test_scope(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, _, _ = make_evidence(tmp_path, scope)
    omitted = gate.build_plan(
        "light",
        [UI_PATH],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert omitted["allowed"] is False
    assert EXISTING_TEST in omitted["reason"]
    assert "omitted changed path" in omitted["reason"]

    extra = gate.build_plan(
        "light",
        scope["changed_paths"] + [DOC_PATH],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert extra["allowed"] is False
    assert DOC_PATH in extra["reason"]
    assert "not in the complete base..tip diff" in extra["reason"]

    new_test = "tests/unit/test_new_light_path.py"
    added_scope = make_repo(
        tmp_path / "added",
        {UI_PATH: "a { color: black; }\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "a { color: white; }\n", EXISTING_TEST: TEST_NEW, new_test: TEST_OLD},
    )
    evidence_added, _, _ = make_evidence(tmp_path / "ev2", added_scope)
    added = gate.build_plan(
        "light",
        added_scope["changed_paths"],
        root=added_scope["repo"],
        base=added_scope["base"],
        tip=added_scope["tip"],
        risk_class="presentational-ui-text",
        evidence=evidence_added,
    )
    assert added["allowed"] is False
    assert new_test in added["reason"]
    assert "expand scope" in added["reason"]


def test_light_refuses_scope_expansion_and_mismatched_class(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["provider"]
    evidence, _, _ = make_evidence(tmp_path, scope)
    mismatch = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert mismatch["allowed"] is False
    assert QUOTA_PATH in mismatch["reason"]
    assert "outside the declared low-risk class" in mismatch["reason"]


@pytest.mark.parametrize(
    "key",
    [
        "diff_id",
        "failure_reproduction",
        "affected_tests",
        "review",
        "smoke_verification",
        "rollback_plan",
        "full_regression_record",
    ],
)
def test_light_requires_every_bound_evidence_key(
    light_scopes: dict[str, dict], tmp_path: Path, key: str
) -> None:
    scope = light_scopes["ui"]
    evidence, _, _ = make_evidence(tmp_path, scope)
    evidence.pop(key)
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is False, plan
    assert key in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


@pytest.mark.parametrize(
    ("role", "options"),
    [
        pytest.param(
            "failure_reproduction",
            {"record_overrides": {"failure_reproduction": {"diff_id": "0" * 64}}},
            id="record-wrong-diff",
        ),
        pytest.param(
            "failure_reproduction",
            {"record_overrides": {"failure_reproduction": {"tip": "0" * 40}}},
            id="record-wrong-tip",
        ),
        pytest.param(
            "failure_reproduction",
            {"record_overrides": {"failure_reproduction": {"outcome": "none"}}},
            id="record-negative-outcome",
        ),
        pytest.param(
            "failure_reproduction",
            {"raw_records": {"failure_reproduction": "this is README text\n"}},
            id="record-non-json",
        ),
        pytest.param(
            "failure_reproduction",
            {"support_overrides": {"failure_reproduction": {"diff_id": "0" * 64}}},
            id="support-wrong-diff",
        ),
        pytest.param(
            "failure_reproduction",
            {"support_overrides": {"failure_reproduction": {"tip": "0" * 40}}},
            id="support-wrong-tip",
        ),
        pytest.param(
            "failure_reproduction",
            {"support_overrides": {"failure_reproduction": {"outcome": "failed"}}},
            id="support-wrong-outcome",
        ),
        pytest.param(
            "failure_reproduction",
            {"support_refs": {"failure_reproduction": "no/such/support.json"}},
            id="support-nonexistent",
        ),
        pytest.param(
            "failure_reproduction",
            {"support_refs": {"failure_reproduction": str(ROOT / "README.md")}},
            id="support-readme-markdown-unbound",
        ),
        pytest.param(
            "smoke_verification",
            {"record_overrides": {"smoke_verification": {"outcome": "failed"}}},
            id="smoke-failed-record",
        ),
        pytest.param(
            "smoke_verification",
            {"raw_records": {"smoke_verification": "plain text\n"}},
            id="smoke-non-json-record",
        ),
        pytest.param(
            "review",
            {"record_overrides": {"review": {"author": "same", "reviewer": "Same"}}},
            id="review-same-author",
        ),
        pytest.param(
            "review",
            {"record_overrides": {"review": {"reviewer": "none"}}},
            id="review-negative-reviewer",
        ),
        pytest.param(
            "review",
            {"record_overrides": {"review": {"outcome": "changes_requested"}}},
            id="review-not-approved",
        ),
        pytest.param(
            "review",
            {"record_overrides": {"review": {"reviewed_diff_id": "0" * 64}}},
            id="review-reviewed-diff-mismatch",
        ),
        pytest.param(
            "review",
            {"record_overrides": {"review": {"reviewed_commit": "0" * 40}}},
            id="review-reviewed-commit-mismatch",
        ),
        pytest.param(
            "review",
            {
                "raw_supports": {
                    "review": (
                        "# review report\nrole: review\noutcome: approved\n"
                        "author: maker-a\nreviewer: reviewer-b\n"
                    )
                }
            },
            id="review-md-support-unbound",
        ),
        pytest.param(
            "rollback_plan",
            {"record_overrides": {"rollback_plan": {"outcome": "unavailable"}}},
            id="rollback-unavailable",
        ),
        pytest.param(
            "rollback_plan",
            {"support_refs": {"rollback_plan": "no/such/rollback.json"}},
            id="rollback-missing-support",
        ),
        pytest.param(
            "full_regression_record",
            {"role_outcomes": {"full_regression_record": "never"}},
            id="full-regression-never",
        ),
        pytest.param(
            "full_regression_record",
            {"record_overrides": {"full_regression_record": {"binding": "wrong"}}},
            id="deferred-regression-wrong-binding",
        ),
        pytest.param(
            "full_regression_record",
            {
                "role_outcomes": {"full_regression_record": "recorded"},
                "record_overrides": {"full_regression_record": {"binding": "wrong"}},
            },
            id="recorded-regression-wrong-binding",
        ),
        pytest.param(
            "full_regression_record",
            {
                "role_outcomes": {"full_regression_record": "recorded"},
                "support_overrides": {"full_regression_record": {"binding": "wrong"}},
            },
            id="recorded-regression-support-wrong-binding",
        ),
        pytest.param(
            "full_regression_record",
            {"support_refs": {"full_regression_record": "no/such/full.json"}},
            id="full-regression-missing-support",
        ),
    ],
)
def test_light_refuses_invalid_or_unverifiable_evidence_records(
    light_scopes: dict[str, dict], tmp_path: Path, role: str, options: dict
) -> None:
    scope = light_scopes["ui"]
    options = dict(options)
    if options.get("role_outcomes", {}).get("full_regression_record") == "never":
        # Force record/support/evidence all to the invalid outcome.
        options["record_overrides"] = {
            "full_regression_record": {"outcome": "never"}
        }
        options["support_overrides"] = {
            "full_regression_record": {"outcome": "never"}
        }
    evidence, _, _ = make_evidence(tmp_path, scope, **options)
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is False, (role, options, plan)
    assert role in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_reused_record_and_supporting_files(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, _, _ = make_evidence(
        tmp_path / "reuse_record",
        scope,
        reuse_record={"smoke_verification": "failure_reproduction"},
    )
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is False
    assert "smoke_verification" in plan["missing_evidence"]
    assert "reused" in plan["reason"]

    evidence2, _, supports = make_evidence(
        tmp_path / "reuse_support",
        scope,
        reuse_support={"smoke_verification": "failure_reproduction"},
    )
    assert supports["smoke_verification"] == supports["failure_reproduction"]
    plan2 = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence2
    )
    assert plan2["allowed"] is False
    assert "smoke_verification" in plan2["missing_evidence"]
    assert "reused" in plan2["reason"]


def test_light_refuses_supporting_artifact_reusing_evidence_record(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, records, _ = make_evidence(tmp_path, scope)
    # Point failure record's supporting reference at another evidence record.
    record_path = records["failure_reproduction"]
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["reference"] = str(records["smoke_verification"])
    record_path.write_text(json.dumps(record), encoding="utf-8")
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is False
    assert "failure_reproduction" in plan["missing_evidence"]
    assert "reuse an evidence record" in plan["reason"]


def test_light_refuses_self_asserted_nonexistent_supporting_records(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, records, _ = make_evidence(tmp_path, scope)
    for role in LIGHT_ROLES:
        record_path = records[role]
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["reference"] = str(tmp_path / f"missing-support-{role}.json")
        record_path.write_text(json.dumps(record), encoding="utf-8")
    for emergency in (False, True):
        plan = build_light(
            scope,
            risk_class="presentational-ui-text",
            evidence=evidence,
            emergency_recovery=emergency,
        )
        assert plan["allowed"] is False, plan
        for role in LIGHT_ROLES:
            assert role in plan["missing_evidence"]
        assert plan["prescribed_mode"] == "full"


def test_light_refuses_affected_test_bypass(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    for fake in ("tests/unit/test_does_not_exist.py", "README.md"):
        evidence, _, _ = make_evidence(tmp_path, scope)
        evidence["affected_tests"] = [fake]
        plan = build_light(
            scope, risk_class="presentational-ui-text", evidence=evidence
        )
        assert plan["allowed"] is False, (fake, plan)
        assert "affected_tests" in plan["missing_evidence"]


def test_light_emergency_recovery_requires_same_valid_records(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["local_text"]
    evidence, _, _ = make_evidence(tmp_path, scope)
    plan = build_light(
        scope,
        risk_class="local-non-shared-state-edit",
        evidence=evidence,
        emergency_recovery=True,
    )
    assert plan["allowed"] is True, plan
    verification = plan["merge_verification"]
    assert verification["emergency_recovery"] is True
    assert verification["post_recovery_full_regression_required"] is True
    assert verification["if_full_regression_red"] == "diagnose or roll back"

    bad_evidence, _, _ = make_evidence(
        tmp_path / "bad",
        scope,
        record_overrides={"rollback_plan": {"outcome": "unavailable"}},
        support_overrides={"rollback_plan": {"outcome": "unavailable"}},
        role_outcomes={"rollback_plan": "unavailable"},
    )
    refused = build_light(
        scope,
        risk_class="local-non-shared-state-edit",
        evidence=bad_evidence,
        emergency_recovery=True,
    )
    assert refused["allowed"] is False
    assert "rollback_plan" in refused["missing_evidence"]


def test_light_refusal_keeps_existing_targeted_and_full_plans_unchanged() -> None:
    unchanged = gate.build_plan("merge", ["core/ai_router.py"])
    assert job_names(unchanged) == ["python-tree"]
    assert unchanged["jobs"][0]["argv"] == ["python", "-m", "pytest", "tests"]
    assert unchanged["risk_tier"] == "full"

    targeted = gate.build_plan(
        "targeted", [EXISTING_TEST], changed_status={EXISTING_TEST: "M"}
    )
    assert job_names(targeted) == ["affected-tests"]
    assert targeted["allowed"] is True
    assert targeted["risk_tier"] == "targeted"

    refused_targeted = gate.build_plan(
        "targeted",
        ["core/ai_router.py", EXISTING_TEST],
        old_sources={"core/ai_router.py": "x = 1\n"},
    )
    assert refused_targeted["allowed"] is False
    assert refused_targeted["prescribed_mode"] == "merge"
    assert refused_targeted["offending_path"] == "core/ai_router.py"
    assert refused_targeted["jobs"] == []


def test_every_plan_carries_same_diff_traceability(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, _, _ = make_evidence(tmp_path, scope)
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is True, plan
    trace = plan["traceability"]
    assert trace["mode"] == "light"
    assert trace["base"] == scope["base"]
    assert trace["tip"] == scope["tip"]
    assert trace["changed_paths"] == scope["changed_paths"]
    assert trace["risk_class"] == "presentational-ui-text"
    assert trace["risk_tier"] == "light"
    assert trace["classification_reasons"]
    assert trace["diff_digest"] == scope["diff_digest"]
    assert trace["diff_identity"] == scope["identity"]

    for mode in ("targeted", "merge", "full"):
        other = gate.build_plan(mode, [EXISTING_TEST], changed_status={EXISTING_TEST: "M"})
        assert other["traceability"]["mode"] == mode
        assert other["traceability"]["base"] == "HEAD"
        assert other["traceability"]["tip"] == "HEAD"
        assert other["traceability"]["changed_paths"] == [EXISTING_TEST]
        assert len(other["traceability"]["diff_identity"]) == 64

    same = independent_identity(
        scope["base"],
        scope["tip"],
        scope["changed_paths"],
        scope["changed_status"],
        scope["diff_digest"],
    )
    other_tip = independent_identity(
        scope["base"],
        "3" * 40,
        scope["changed_paths"],
        scope["changed_status"],
        scope["diff_digest"],
    )
    other_content = independent_identity(
        scope["base"],
        scope["tip"],
        scope["changed_paths"],
        scope["changed_status"],
        independent_digest(scope["diff_text"] + "\n"),
    )
    assert len({same, other_tip, other_content}) == 3


def test_cli_light_accepts_real_git_scope_with_bound_records(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["provider"]
    evidence, records, _ = make_evidence(tmp_path, scope)
    proc = cli(
        "--mode",
        "light",
        "--root",
        str(scope["repo"]),
        "--base",
        scope["base"],
        "--tip",
        scope["tip"],
        "--changed",
        *scope["changed_paths"],
        "--risk-class",
        "provider-error-classification",
        "--diff-id",
        scope["identity"],
        "--reviewed-diff-id",
        scope["identity"],
        "--failure-reference",
        str(records["failure_reproduction"]),
        "--failure-outcome",
        "reproduced_before_fix",
        "--affected-test",
        EXISTING_TEST,
        "--author",
        "maker-a",
        "--reviewer",
        "reviewer-b",
        "--review-verdict",
        "approved",
        "--review-reference",
        str(records["review"]),
        "--review-outcome",
        "approved",
        "--smoke-reference",
        str(records["smoke_verification"]),
        "--smoke-outcome",
        "passed",
        "--rollback-reference",
        str(records["rollback_plan"]),
        "--rollback-status",
        "available",
        "--full-regression-reference",
        str(records["full_regression_record"]),
        "--full-regression-status",
        "deferred",
    )
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is True, plan
    assert plan["traceability"]["base"] == scope["base"]
    assert plan["traceability"]["tip"] == scope["tip"]
    assert plan["traceability"]["diff_digest"] == scope["diff_digest"]
    assert plan["traceability"]["diff_identity"] == scope["identity"]
    assert job_names(plan) == ["affected-tests"]


def test_cli_light_refuses_omitted_paths_in_real_git_diff(
    light_scopes: dict[str, dict],
) -> None:
    scope = light_scopes["provider"]
    proc = cli(
        "--mode",
        "light",
        "--root",
        str(scope["repo"]),
        "--base",
        scope["base"],
        "--tip",
        scope["tip"],
        "--changed",
        QUOTA_PATH,
        "--risk-class",
        "provider-error-classification",
    )
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is False, plan
    assert "omitted changed path" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_cli_light_refuses_nonexistent_equal_and_non_ancestor_revisions(
    light_scopes: dict[str, dict],
) -> None:
    scope = light_scopes["provider"]
    for base_arg, tip_arg in (
        (scope["base"], scope["tip"] + "dead"),
        (scope["base"], scope["base"]),
        (scope["tip"], scope["base"]),
    ):
        proc = cli(
            "--mode",
            "light",
            "--root",
            str(scope["repo"]),
            "--base",
            base_arg,
            "--tip",
            tip_arg,
            "--changed",
            *scope["changed_paths"],
            "--risk-class",
            "provider-error-classification",
        )
        assert proc.returncode == 0, proc.stderr
        plan = json.loads(proc.stdout)
        assert plan["allowed"] is False, (base_arg, tip_arg, plan)
        assert plan["prescribed_mode"] == "full"
        assert plan["jobs"] == []


def test_cli_light_refuses_invalid_evidence_records(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["provider"]
    evidence, records, _ = make_evidence(
        tmp_path,
        scope,
        record_overrides={"failure_reproduction": {"outcome": "none"}},
        support_overrides={"failure_reproduction": {"outcome": "none"}},
        role_outcomes={"failure_reproduction": "none"},
    )
    proc = cli(
        "--mode",
        "light",
        "--root",
        str(scope["repo"]),
        "--base",
        scope["base"],
        "--tip",
        scope["tip"],
        "--changed",
        *scope["changed_paths"],
        "--risk-class",
        "provider-error-classification",
        "--diff-id",
        scope["identity"],
        "--failure-reference",
        str(records["failure_reproduction"]),
        "--failure-outcome",
        "reproduced_before_fix",
        "--affected-test",
        EXISTING_TEST,
        "--review-reference",
        str(records["review"]),
        "--review-outcome",
        "approved",
        "--smoke-reference",
        str(records["smoke_verification"]),
        "--smoke-outcome",
        "passed",
        "--rollback-reference",
        str(records["rollback_plan"]),
        "--rollback-outcome",
        "available",
        "--full-regression-reference",
        str(records["full_regression_record"]),
        "--full-regression-outcome",
        "deferred",
    )
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is False, plan
    assert "failure_reproduction" in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"


def test_cli_merge_and_full_do_not_require_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    proc = cli("--mode", "merge", "--changed", "core/ai_router.py")
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is True
    assert job_names(plan) == ["python-tree"]
