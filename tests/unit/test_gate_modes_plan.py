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

PROVIDER_PATH = "core/ai_router.py"
UI_PATH = "web/src/lib/format.ts"
LOCAL_PATH = "cli/tui/dashboard.py"
DOC_PATH = "AGENTS.md"


def light_evidence(
    changed_paths: list[str],
    changed_status: dict[str, str],
    *,
    affected_tests: list[str] | None = None,
    **overrides: object,
) -> dict:
    identity = gate.diff_identity(
        changed_paths,
        base="HEAD",
        tip="HEAD",
        changed_status=changed_status,
    )
    evidence = {
        "diff_id": identity,
        "failure_reproduction": "regression test failed before the fix and passes after it",
        "affected_tests": [EXISTING_TEST] if affected_tests is None else affected_tests,
        "author": "maker-a",
        "reviewer": "reviewer-b",
        "smoke_verification": "short merged health smoke passed",
        "rollback_plan": "revert the merge commit; no data migration involved",
        "full_regression_record": "batched full regression recorded for 2026-12-31",
    }
    evidence.update(overrides)
    return evidence


@pytest.mark.parametrize(
    ("risk_class", "path"),
    [
        pytest.param("provider-error-classification", PROVIDER_PATH, id="provider-error-classification"),
        pytest.param("presentational-ui-text", UI_PATH, id="presentational-ui-text"),
        pytest.param("local-non-shared-state-edit", LOCAL_PATH, id="local-non-shared-state-edit"),
    ],
)
def test_light_accepts_each_named_narrow_low_risk_class(
    risk_class: str, path: str
) -> None:
    changed = [path]
    status = {path: "M"}
    plan = gate.build_plan(
        "light",
        changed,
        changed_status=status,
        risk_class=risk_class,
        evidence=light_evidence(changed, status),
    )
    assert plan["allowed"] is True, plan
    assert plan["risk_tier"] == "light"
    assert plan["risk_class"] == risk_class
    assert job_names(plan) == ["affected-tests"]
    argv = plan["jobs"][0]["argv"]
    assert argv[-1] == EXISTING_TEST
    assert not has_deselectors(plan)
    verification = plan["merge_verification"]
    assert verification["short_smoke"] == "short merged health smoke passed"
    assert verification["rollback_ready"].startswith("revert the merge commit")
    assert verification["full_regression_deferred"] is True
    assert verification["full_regression_record"]
    assert verification["if_full_regression_red"] == "diagnose or roll back"


def test_light_allows_existing_test_and_markdown_auxiliary_paths() -> None:
    changed = [UI_PATH, EXISTING_TEST, DOC_PATH]
    status = {path: "M" for path in changed}
    plan = gate.build_plan(
        "light",
        changed,
        changed_status=status,
        risk_class="presentational-ui-text",
        evidence=light_evidence(changed, status, affected_tests=[EXISTING_TEST]),
    )
    assert plan["allowed"] is True, plan
    assert job_names(plan) == ["affected-tests"]
    assert plan["jobs"][0]["argv"][-1] == EXISTING_TEST
    assert "AGENTS.md" not in plan["jobs"][0]["argv"]


def test_light_evidence_affected_tests_drive_the_explicit_job() -> None:
    changed = [LOCAL_PATH]
    status = {LOCAL_PATH: "M"}
    plan = gate.build_plan(
        "light",
        changed,
        changed_status=status,
        risk_class="local-non-shared-state-edit",
        evidence=light_evidence(changed, status, affected_tests=[OTHER_EXISTING_TEST]),
    )
    assert plan["allowed"] is True, plan
    assert plan["jobs"][0]["argv"] == gate.PYTEST + [OTHER_EXISTING_TEST]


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
    category: str, path: str
) -> None:
    status = {path: "M"}
    plan = gate.build_plan(
        "light",
        [path],
        changed_status=status,
        risk_class="local-non-shared-state-edit",
        evidence=light_evidence([path], status),
    )
    assert plan["allowed"] is False, plan
    assert plan["risk_tier"] == "high"
    assert category in plan["high_risk_categories"]
    assert category in plan["reason"]
    assert "quiescence" in plan["reason"]
    assert "owner" in plan["reason"]
    assert "identity" in plan["reason"]
    assert "resource" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_unknown_and_missing_low_risk_classes() -> None:
    path = LOCAL_PATH
    status = {path: "M"}
    missing = gate.build_plan("light", [path], changed_status=status)
    assert missing["allowed"] is False
    assert "ordinary code is never automatically low-risk" in missing["reason"]
    assert missing["prescribed_mode"] == "full"
    assert missing["risk_tier"] == "full"

    unknown = gate.build_plan(
        "light",
        [path],
        changed_status=status,
        risk_class="ordinary-bugfix",
        evidence=light_evidence([path], status),
    )
    assert unknown["allowed"] is False
    assert "unknown low-risk class" in unknown["reason"]
    assert "local-non-shared-state-edit" in unknown["known_low_risk_classes"]
    assert unknown["prescribed_mode"] == "full"


def test_light_refuses_unbounded_scope_by_path_count() -> None:
    changed = [f"web/src/views/View{i}.svelte" for i in range(9)]
    status = {path: "M" for path in changed}
    plan = gate.build_plan(
        "light",
        changed,
        changed_status=status,
        risk_class="presentational-ui-text",
        evidence=light_evidence(changed, status),
    )
    assert plan["allowed"] is False
    assert "unbounded" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_empty_unsafe_and_unproven_scope() -> None:
    empty = gate.build_plan(
        "light", [], risk_class="presentational-ui-text", evidence={}
    )
    assert empty["allowed"] is False
    assert empty["prescribed_mode"] == "full"

    unsafe = gate.build_plan(
        "light",
        ["../outside.py"],
        changed_status={"../outside.py": "M"},
        risk_class="local-non-shared-state-edit",
        evidence={},
    )
    assert unsafe["allowed"] is False
    assert "safe repo-relative path" in unsafe["reason"]

    unproven = gate.build_plan(
        "light",
        [LOCAL_PATH],
        changed_status=None,
        risk_class="local-non-shared-state-edit",
        evidence={},
    )
    assert unproven["allowed"] is False
    assert "no git status proof" in unproven["reason"]


@pytest.mark.parametrize("code", ["A", "D", "R100"])
def test_light_refuses_non_modification_status_as_scope_expansion(code: str) -> None:
    status = {UI_PATH: code}
    plan = gate.build_plan(
        "light",
        [UI_PATH],
        changed_status=status,
        risk_class="presentational-ui-text",
        evidence=light_evidence([UI_PATH], status),
    )
    assert plan["allowed"] is False
    assert "expand scope" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_added_test_file_as_scope_expansion() -> None:
    new_test = "tests/unit/test_new_light_path.py"
    changed = [UI_PATH, new_test]
    status = {UI_PATH: "M", new_test: "A"}
    plan = gate.build_plan(
        "light",
        changed,
        changed_status=status,
        risk_class="presentational-ui-text",
        evidence=light_evidence(changed, status, affected_tests=[new_test]),
    )
    assert plan["allowed"] is False
    assert new_test in plan["reason"]
    assert "Added" in plan["reason"] or "Additions" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_extra_path_outside_declared_class() -> None:
    changed = [UI_PATH, PROVIDER_PATH]
    status = {path: "M" for path in changed}
    plan = gate.build_plan(
        "light",
        changed,
        changed_status=status,
        risk_class="presentational-ui-text",
        evidence=light_evidence(changed, status),
    )
    assert plan["allowed"] is False
    assert plan["offending_path"] == PROVIDER_PATH
    assert "outside the declared low-risk class" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_declared_class_not_matching_any_path() -> None:
    status = {DOC_PATH: "M"}
    plan = gate.build_plan(
        "light",
        [DOC_PATH],
        changed_status=status,
        risk_class="presentational-ui-text",
        evidence=light_evidence([DOC_PATH], status),
    )
    assert plan["allowed"] is False
    assert "no changed path belongs to declared low-risk class" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


@pytest.mark.parametrize(
    "key",
    [
        "diff_id",
        "failure_reproduction",
        "affected_tests",
        "author",
        "reviewer",
        "smoke_verification",
        "rollback_plan",
        "full_regression_record",
    ],
)
def test_light_requires_every_same_diff_evidence_and_review_marker(key: str) -> None:
    path = LOCAL_PATH
    status = {path: "M"}
    evidence = light_evidence([path], status)
    evidence.pop(key)
    plan = gate.build_plan(
        "light",
        [path],
        changed_status=status,
        risk_class="local-non-shared-state-edit",
        evidence=evidence,
    )
    assert plan["allowed"] is False, plan
    assert key in plan["missing_evidence"]
    assert key in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []
    assert plan["traceability"]["diff_identity"]


def test_light_requires_non_author_reviewer() -> None:
    path = LOCAL_PATH
    status = {path: "M"}
    plan = gate.build_plan(
        "light",
        [path],
        changed_status=status,
        risk_class="local-non-shared-state-edit",
        evidence=light_evidence([path], status, author="same-person", reviewer="Same-Person"),
    )
    assert plan["allowed"] is False
    assert "independent_review" in plan["missing_evidence"]
    assert "independent of the author" in plan["reason"]


def test_light_rejects_review_evidence_from_another_diff() -> None:
    path = LOCAL_PATH
    status = {path: "M"}
    evidence = light_evidence([path], status, diff_id="0" * 64)
    plan = gate.build_plan(
        "light",
        [path],
        changed_status=status,
        risk_class="local-non-shared-state-edit",
        evidence=evidence,
    )
    assert plan["allowed"] is False
    assert "diff_id" in plan["missing_evidence"]
    assert "does not match this diff's traceability.diff_identity" in plan["reason"]
    assert plan["traceability"]["diff_identity"] != "0" * 64


def test_light_requires_pytest_paths_for_affected_tests() -> None:
    path = LOCAL_PATH
    status = {path: "M"}
    for bad in ([], ["README.md"], ["../escape.py"]):
        plan = gate.build_plan(
            "light",
            [path],
            changed_status=status,
            risk_class="local-non-shared-state-edit",
            evidence=light_evidence([path], status, affected_tests=bad),
        )
        assert plan["allowed"] is False, (bad, plan)
        assert "affected_tests" in plan["missing_evidence"]
        assert plan["prescribed_mode"] == "full"


def test_light_emergency_recovery_uses_short_gate_and_owes_full_regression_after() -> None:
    path = LOCAL_PATH
    status = {path: "M"}
    plan = gate.build_plan(
        "light",
        [path],
        changed_status=status,
        risk_class="local-non-shared-state-edit",
        evidence=light_evidence([path], status),
        emergency_recovery=True,
    )
    assert plan["allowed"] is True, plan
    verification = plan["merge_verification"]
    assert verification["emergency_recovery"] is True
    assert verification["post_recovery_full_regression_required"] is True
    assert verification["full_regression_record"]
    assert verification["if_full_regression_red"] == "diagnose or roll back"

    missing_record = light_evidence([path], status)
    missing_record.pop("full_regression_record")
    refused = gate.build_plan(
        "light",
        [path],
        changed_status=status,
        risk_class="local-non-shared-state-edit",
        evidence=missing_record,
        emergency_recovery=True,
    )
    assert refused["allowed"] is False
    assert "full_regression_record" in refused["missing_evidence"]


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


def test_every_plan_carries_same_diff_traceability() -> None:
    changed = [UI_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    identity = gate.diff_identity(
        changed, base="base-ref", tip="tip-sha", changed_status=status
    )
    evidence = light_evidence(changed, status, diff_id=identity)
    light = gate.build_plan(
        "light",
        changed,
        base="base-ref",
        tip="tip-sha",
        changed_status=status,
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert light["allowed"] is True, light
    trace = light["traceability"]
    assert trace["mode"] == "light"
    assert trace["base"] == "base-ref"
    assert trace["tip"] == "tip-sha"
    assert trace["changed_paths"] == changed
    assert trace["risk_class"] == "presentational-ui-text"
    assert trace["risk_tier"] == "light"
    assert trace["classification_reasons"]
    assert trace["diff_identity"] == identity

    for mode in ("targeted", "merge", "full"):
        plan = gate.build_plan(mode, [EXISTING_TEST], changed_status={EXISTING_TEST: "M"})
        assert plan["traceability"]["mode"] == mode
        assert plan["traceability"]["base"] == "HEAD"
        assert plan["traceability"]["tip"] == "HEAD"
        assert plan["traceability"]["changed_paths"] == [EXISTING_TEST]
        assert len(plan["traceability"]["diff_identity"]) == 64

    same = gate.diff_identity(changed, base="a", tip="b", changed_status=status)
    other_tip = gate.diff_identity(changed, base="a", tip="c", changed_status=status)
    other_status = gate.diff_identity(
        changed, base="a", tip="b", changed_status={**status, UI_PATH: "A"}
    )
    assert len({same, other_tip, other_status}) == 3


def test_cli_light_reports_unknown_class_with_traceability() -> None:
    proc = cli(
        "--mode",
        "light",
        "--risk-class",
        "not-a-low-risk-class",
        "--changed",
        LOCAL_PATH,
    )
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["mode"] == "light"
    assert plan["allowed"] is False
    assert plan["prescribed_mode"] == "full"
    assert plan["traceability"]["base"] == "HEAD"
    assert plan["traceability"]["tip"]
    assert len(plan["traceability"]["diff_identity"]) == 64
