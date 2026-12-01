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
