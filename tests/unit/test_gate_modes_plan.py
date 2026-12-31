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

BASE = "1" * 40
TIP = "2" * 40
PROVIDER_PATH = "core/ai_router.py"
QUOTA_PATH = "core/llm_quota.py"
UI_PATH = "web/src/app.css"
LOCAL_PATH = "cli/completer.py"
DOC_PATH = "docs/release-checks.md"
TEMPLATE_PATH = "templates/agent_prompt.md"
REFERENCE = str(ROOT / EXISTING_TEST)
_MISSING = object()

PROVIDER_OLD = (
    "def _is_spent_credit(err):\n"
    "    return False\n"
    "\n"
    "def _failover():\n"
    "    return True\n"
)
PROVIDER_NEW = (
    "def _is_spent_credit(err):\n"
    "    return bool(str(err).strip())\n"
    "\n"
    "def _failover():\n"
    "    return True\n"
)
QUOTA_OLD = (
    "def is_quota_exhausted(err):\n"
    "    return False\n"
)
QUOTA_NEW = (
    "def is_quota_exhausted(err):\n"
    "    return bool(str(err).strip())\n"
)
LOCAL_OLD = (
    "def _get_bottom_toolbar():\n"
    "    return 'old'\n"
    "\n"
    "flash_state = None\n"
)
LOCAL_NEW = (
    "def _get_bottom_toolbar():\n"
    "    return 'new'\n"
    "\n"
    "flash_state = None\n"
)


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


def line_patch(
    path: str, old_line: int, new_line: int, old: str, new: str
) -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -{old_line},1 +{new_line},1 @@\n"
        f"-{old}\n"
        f"+{new}\n"
    )


def generic_patch(path: str, *, old: str = "x = 1", new: str = "x = 2") -> str:
    return line_patch(path, 1, 1, old, new)


def make_evidence(
    changed_paths: list[str],
    status: dict[str, str],
    diff_text: str,
    *,
    base: str = BASE,
    tip: str = TIP,
    **overrides: object,
) -> dict:
    digest = independent_digest(diff_text)
    identity = independent_identity(base, tip, changed_paths, status, digest)
    evidence: dict = {
        "diff_id": identity,
        "reviewed_diff_id": identity,
        "failure_reproduction": {
            "reference": REFERENCE,
            "outcome": "reproduced_before_fix",
        },
        "affected_tests": [EXISTING_TEST],
        "author": "maker-a",
        "reviewer": "reviewer-b",
        "review_verdict": "approved",
        "smoke_verification": {"reference": REFERENCE, "outcome": "passed"},
        "rollback_plan": {"reference": "revert-merge-commit", "status": "available"},
        "full_regression_record": {
            "reference": "batched-full-regression-2026-12-31",
            "status": "recorded",
        },
    }
    evidence.update(overrides)
    return evidence


def build_light(
    changed_paths: list[str],
    *,
    risk_class: str,
    diff_text: str,
    status: dict[str, str] | None = None,
    old_sources: dict[str, str | None] | None = None,
    new_sources: dict[str, str | None] | None = None,
    evidence: dict | None = None,
    base: str = BASE,
    tip: str = TIP,
    diff_digest: object = _MISSING,
    root: Path | None = None,
    **kwargs: object,
) -> dict:
    if status is None:
        status = {path: "M" for path in changed_paths}
    if diff_digest is _MISSING:
        digest = independent_digest(diff_text)
    else:
        digest = diff_digest
    if evidence is None:
        evidence = make_evidence(
            changed_paths, status, diff_text, base=base, tip=tip
        )
    return gate.build_plan(
        "light",
        changed_paths,
        root=root,
        base=base,
        tip=tip,
        old_sources=old_sources,
        new_sources=new_sources,
        changed_status=status,
        diff_digest=digest,
        diff_text=diff_text,
        risk_class=risk_class,
        evidence=evidence,
        **kwargs,
    )


def provider_scope() -> tuple[list[str], dict[str, str], str, dict, dict]:
    changed = [PROVIDER_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    diff_text = line_patch(
        PROVIDER_PATH, 2, 2, "    return False", "    return bool(str(err).strip())"
    ) + generic_patch(EXISTING_TEST)
    old_sources = {PROVIDER_PATH: PROVIDER_OLD}
    new_sources = {PROVIDER_PATH: PROVIDER_NEW}
    return changed, status, diff_text, old_sources, new_sources


def quota_scope() -> tuple[list[str], dict[str, str], str, dict, dict]:
    changed = [QUOTA_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    diff_text = line_patch(
        QUOTA_PATH, 2, 2, "    return False", "    return bool(str(err).strip())"
    ) + generic_patch(EXISTING_TEST)
    old_sources = {QUOTA_PATH: QUOTA_OLD}
    new_sources = {QUOTA_PATH: QUOTA_NEW}
    return changed, status, diff_text, old_sources, new_sources


def ui_scope() -> tuple[list[str], dict[str, str], str, dict, dict]:
    changed = [UI_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    diff_text = line_patch(
        UI_PATH, 1, 1, "a { color: black; }", "a { color: white; }"
    ) + generic_patch(EXISTING_TEST)
    return changed, status, diff_text, {}, {}


def local_scope() -> tuple[list[str], dict[str, str], str, dict, dict]:
    changed = [LOCAL_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    diff_text = line_patch(
        LOCAL_PATH, 2, 2, "    return 'old'", "    return 'new'"
    ) + generic_patch(EXISTING_TEST)
    old_sources = {LOCAL_PATH: LOCAL_OLD}
    new_sources = {LOCAL_PATH: LOCAL_NEW}
    return changed, status, diff_text, old_sources, new_sources


@pytest.mark.parametrize(
    ("risk_class", "builder"),
    [
        pytest.param("provider-error-classification", provider_scope, id="provider-ai-router"),
        pytest.param("provider-error-classification", quota_scope, id="provider-quota"),
        pytest.param("presentational-ui-text", ui_scope, id="presentational-css"),
        pytest.param("local-non-shared-state-edit", local_scope, id="local-completer"),
    ],
)
def test_light_accepts_provably_bounded_low_risk_classes(
    risk_class: str, builder
) -> None:
    changed, status, diff_text, old_sources, new_sources = builder()
    plan = build_light(
        changed,
        risk_class=risk_class,
        diff_text=diff_text,
        status=status,
        old_sources=old_sources,
        new_sources=new_sources,
    )
    assert plan["allowed"] is True, plan
    assert plan["risk_tier"] == "light"
    assert plan["risk_class"] == risk_class
    assert plan["traceability"]["base"] == BASE
    assert plan["traceability"]["tip"] == TIP
    assert plan["traceability"]["diff_digest"] == independent_digest(diff_text)
    assert plan["traceability"]["diff_identity"] == independent_identity(
        BASE, TIP, changed, status, independent_digest(diff_text)
    )
    assert job_names(plan) == ["affected-tests"]
    assert plan["jobs"][0]["argv"][-1] == EXISTING_TEST
    assert not has_deselectors(plan)
    assert plan["merge_verification"]["short_smoke"] == "passed"
    assert plan["merge_verification"]["rollback_ready"] == "available"
    assert plan["merge_verification"]["full_regression_deferred"] is True
    assert plan["merge_verification"]["full_regression_record"]["status"] == "recorded"


def test_light_allows_non_executable_doc_auxiliary_but_not_templates() -> None:
    changed, status, diff_text, _, _ = ui_scope()
    doc_changed = [UI_PATH, DOC_PATH, EXISTING_TEST]
    doc_status = {path: "M" for path in doc_changed}
    doc_diff = (
        line_patch(UI_PATH, 1, 1, "a { color: black; }", "a { color: white; }")
        + generic_patch(DOC_PATH)
        + generic_patch(EXISTING_TEST)
    )
    plan = build_light(
        doc_changed,
        risk_class="presentational-ui-text",
        diff_text=doc_diff,
        status=doc_status,
    )
    assert plan["allowed"] is True, plan
    assert DOC_PATH not in plan["jobs"][0]["argv"]

    template_changed = [UI_PATH, TEMPLATE_PATH, EXISTING_TEST]
    template_status = {path: "M" for path in template_changed}
    template_diff = (
        line_patch(UI_PATH, 1, 1, "a { color: black; }", "a { color: white; }")
        + generic_patch(TEMPLATE_PATH)
        + generic_patch(EXISTING_TEST)
    )
    refused = build_light(
        template_changed,
        risk_class="presentational-ui-text",
        diff_text=template_diff,
        status=template_status,
        evidence=make_evidence(
            template_changed, template_status, template_diff
        ),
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


def test_light_refuses_nested_doc_and_agents_md_and_state_writing_ui() -> None:
    for extra in ("docs/nested/guide.md", "AGENTS.md", "web/src/views/NewStateProject.svelte"):
        changed = [UI_PATH, extra, EXISTING_TEST]
        status = {path: "M" for path in changed}
        diff_text = (
            line_patch(UI_PATH, 1, 1, "a { color: black; }", "a { color: white; }")
            + generic_patch(extra)
            + generic_patch(EXISTING_TEST)
        )
        plan = build_light(
            changed,
            risk_class="presentational-ui-text",
            diff_text=diff_text,
            status=status,
            evidence=make_evidence(changed, status, diff_text),
        )
        assert plan["allowed"] is False, (extra, plan)
        assert extra in plan["reason"]
        assert plan["prescribed_mode"] == "full"


def test_light_refuses_historical_failover_policy_edit_inside_allowed_file() -> None:
    changed = [PROVIDER_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    old = (
        "FAILOVER_EXCEPTIONS = ()\n"
        "\n"
        "class AIGateway:\n"
        "    def _binding_service_tier(self):\n"
        "        return 'flex'\n"
    )
    new = (
        "FAILOVER_EXCEPTIONS = ()\n"
        "_FLEX_STANDARD_FALLBACK_ERRORS = ()\n"
        "\n"
        "class AIGateway:\n"
        "    def _binding_service_tier(self):\n"
        "        return None\n"
    )
    diff_text = (
        line_patch(
            PROVIDER_PATH,
            2,
            2,
            "",
            "_FLEX_STANDARD_FALLBACK_ERRORS = ()",
        )
        + generic_patch(EXISTING_TEST)
    )
    plan = build_light(
        changed,
        risk_class="provider-error-classification",
        diff_text=diff_text,
        status=status,
        old_sources={PROVIDER_PATH: old},
        new_sources={PROVIDER_PATH: new},
    )
    assert plan["allowed"] is False
    assert "outside the allowed symbols" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_disallowed_edit_inside_allowed_python_file_symbol_gap() -> None:
    changed, status, _, old_sources, _ = provider_scope()
    diff_text = (
        line_patch(PROVIDER_PATH, 5, 5, "    return True", "    return False")
        + generic_patch(EXISTING_TEST)
    )
    plan = build_light(
        changed,
        risk_class="provider-error-classification",
        diff_text=diff_text,
        status=status,
        old_sources=old_sources,
        new_sources={PROVIDER_PATH: PROVIDER_NEW},
    )
    assert plan["allowed"] is False
    assert "outside the allowed symbols" in plan["reason"]


def test_light_refuses_disallowed_local_state_edit_in_allowed_file() -> None:
    changed, status, _, old_sources, _ = local_scope()
    diff_text = (
        line_patch(LOCAL_PATH, 4, 4, "flash_state = None", "flash_state = {}")
        + generic_patch(EXISTING_TEST)
    )
    plan = build_light(
        changed,
        risk_class="local-non-shared-state-edit",
        diff_text=diff_text,
        status=status,
        old_sources=old_sources,
        new_sources={LOCAL_PATH: LOCAL_NEW.replace("flash_state = None", "flash_state = {}")},
    )
    assert plan["allowed"] is False
    assert "outside the allowed symbols" in plan["reason"]


def test_light_refuses_forbidden_added_css_tokens() -> None:
    changed = [UI_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    diff_text = (
        line_patch(UI_PATH, 1, 1, "a { color: black; }", "@import url(evil.css);")
        + generic_patch(EXISTING_TEST)
    )
    plan = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
    )
    assert plan["allowed"] is False
    assert "disallowed token" in plan["reason"]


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
    diff_text = line_patch(path, 1, 1, "old", "new")
    plan = build_light(
        [path],
        risk_class="local-non-shared-state-edit",
        diff_text=diff_text,
        status=status,
        evidence=make_evidence([path], status, diff_text),
    )
    assert plan["allowed"] is False, plan
    assert plan["risk_tier"] == "high"
    assert category in plan["high_risk_categories"]
    assert category in plan["reason"]
    for word in ("quiescence", "owner", "identity", "resource"):
        assert word in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_unknown_and_missing_low_risk_classes() -> None:
    changed, status, diff_text, old_sources, new_sources = local_scope()
    missing = gate.build_plan(
        "light",
        changed,
        base=BASE,
        tip=TIP,
        old_sources=old_sources,
        new_sources=new_sources,
        changed_status=status,
        diff_digest=independent_digest(diff_text),
        diff_text=diff_text,
        evidence=make_evidence(changed, status, diff_text),
    )
    assert missing["allowed"] is False
    assert "ordinary code is never automatically low-risk" in missing["reason"]
    assert missing["prescribed_mode"] == "full"
    assert missing["risk_tier"] == "full"

    unknown = build_light(
        changed,
        risk_class="ordinary-bugfix",
        diff_text=diff_text,
        status=status,
        old_sources=old_sources,
        new_sources=new_sources,
    )
    assert unknown["allowed"] is False
    assert "unknown low-risk class" in unknown["reason"]
    assert "local-non-shared-state-edit" in unknown["known_low_risk_classes"]
    assert unknown["prescribed_mode"] == "full"


def test_light_refuses_unbounded_scope_by_path_count() -> None:
    changed = [f"web/src/app.css" for _ in range(9)]
    changed = [f"docs/doc{i}.md" for i in range(9)]
    status = {path: "M" for path in changed}
    diff_text = "".join(generic_patch(path) for path in changed)
    plan = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
    )
    assert plan["allowed"] is False
    assert "unbounded" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_empty_unsafe_and_unproven_scope() -> None:
    empty = gate.build_plan(
        "light", [], risk_class="presentational-ui-text", evidence={}
    )
    assert empty["allowed"] is False
    assert empty["prescribed_mode"] == "full"

    unsafe = gate.build_plan(
        "light",
        ["../outside.py"],
        base=BASE,
        tip=TIP,
        changed_status={"../outside.py": "M"},
        evidence={},
    )
    assert unsafe["allowed"] is False
    assert "safe repo-relative path" in unsafe["reason"]

    unproven = build_light(
        [UI_PATH],
        risk_class="presentational-ui-text",
        diff_text=line_patch(UI_PATH, 1, 1, "a", "b"),
        status={UI_PATH: "M"},
        evidence={},
    )
    # Missing evidence is refused; removing status proof is refused earlier.
    assert unproven["allowed"] is False
    no_status = gate.build_plan(
        "light",
        [UI_PATH],
        base=BASE,
        tip=TIP,
        changed_status=None,
        diff_digest=independent_digest(line_patch(UI_PATH, 1, 1, "a", "b")),
        diff_text=line_patch(UI_PATH, 1, 1, "a", "b"),
        risk_class="presentational-ui-text",
        evidence={},
    )
    assert no_status["allowed"] is False
    assert "status proof" in no_status["reason"]


def test_light_refuses_omitted_extra_and_incomplete_diff_scope() -> None:
    changed = [UI_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    diff_text = (
        line_patch(UI_PATH, 1, 1, "a", "b") + generic_patch(EXISTING_TEST)
    )

    omitted = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status={**status, "core/state_service.py": "M"},
    )
    assert omitted["allowed"] is False
    assert "omitted changed path core/state_service.py" in omitted["reason"]
    assert omitted["offending_path"] == "core/state_service.py"

    extra_path = "core/random_edit.py"
    status_extra = {**status, extra_path: "M"}
    extra = build_light(
        changed + [extra_path],
        risk_class="presentational-ui-text",
        diff_text=diff_text + generic_patch(extra_path),
        status=status_extra,
        evidence=make_evidence(
            changed + [extra_path], status_extra, diff_text + generic_patch(extra_path)
        ),
    )
    assert extra["allowed"] is False
    assert extra_path in extra["reason"]
    assert extra["prescribed_mode"] == "full"

    missing_hunk = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=generic_patch(EXISTING_TEST),
        status=status,
        evidence=make_evidence(changed, status, generic_patch(EXISTING_TEST)),
    )
    assert missing_hunk["allowed"] is False
    assert "no provable text diff hunk" in missing_hunk["reason"]


@pytest.mark.parametrize("code", ["A", "D", "R100", "T"])
def test_light_refuses_non_modification_status_as_scope_expansion(code: str) -> None:
    changed = [UI_PATH]
    status = {UI_PATH: code}
    diff_text = line_patch(UI_PATH, 1, 1, "a", "b")
    plan = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
        evidence=make_evidence(changed, status, diff_text),
    )
    assert plan["allowed"] is False
    assert "expand scope" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_added_test_file_and_affected_test_bypass() -> None:
    new_test = "tests/unit/test_new_light_path.py"
    changed = [UI_PATH, EXISTING_TEST, new_test]
    status = {UI_PATH: "M", EXISTING_TEST: "M", new_test: "A"}
    diff_text = (
        line_patch(UI_PATH, 1, 1, "a", "b")
        + generic_patch(EXISTING_TEST)
        + line_patch(new_test, 1, 1, "old", "new")
    )
    declared_added = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
        evidence=make_evidence(
            changed, status, diff_text, affected_tests=[EXISTING_TEST, new_test]
        ),
    )
    assert declared_added["allowed"] is False
    assert new_test in declared_added["reason"]
    assert "expand scope" in declared_added["reason"]

    # Complete diff contains an added test, but caller declares only allowed file.
    changed_existing = [UI_PATH, EXISTING_TEST]
    status_existing = {path: "M" for path in changed_existing}
    omitted_added = build_light(
        changed_existing,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
    )
    assert omitted_added["allowed"] is False
    assert new_test in omitted_added["reason"]
    assert "omitted changed path" in omitted_added["reason"]

    # Added test supplied only as affected-test is still caught by complete diff.
    evidence_added = make_evidence(
        changed_existing,
        status_existing,
        diff_text,
        affected_tests=[new_test],
    )
    added_only = build_light(
        changed_existing,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status_existing,
        evidence=evidence_added,
    )
    assert added_only["allowed"] is False
    assert new_test in added_only["reason"]

    # Nonexistent test supplied only as affected-test is refused by evidence.
    clean_diff = line_patch(UI_PATH, 1, 1, "a", "b") + generic_patch(EXISTING_TEST)
    evidence_missing = make_evidence(
        changed_existing,
        status_existing,
        clean_diff,
        affected_tests=["tests/unit/test_does_not_exist.py"],
    )
    missing_only = build_light(
        changed_existing,
        risk_class="presentational-ui-text",
        diff_text=clean_diff,
        status=status_existing,
        evidence=evidence_missing,
    )
    assert missing_only["allowed"] is False
    assert "affected_tests" in missing_only["missing_evidence"]


def test_light_refuses_scope_expansion_extra_path_outside_declared_class() -> None:
    changed = [UI_PATH, PROVIDER_PATH]
    status = {path: "M" for path in changed}
    diff_text = line_patch(UI_PATH, 1, 1, "a", "b") + line_patch(
        PROVIDER_PATH, 2, 2, "    return False", "    return True"
    )
    plan = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
        old_sources={PROVIDER_PATH: PROVIDER_OLD},
        new_sources={PROVIDER_PATH: PROVIDER_NEW},
        evidence=make_evidence(changed, status, diff_text),
    )
    assert plan["allowed"] is False
    assert plan["offending_path"] == PROVIDER_PATH
    assert "outside the declared low-risk class" in plan["reason"]


def test_light_refuses_declared_class_not_matching_any_path() -> None:
    changed = [DOC_PATH]
    status = {DOC_PATH: "M"}
    diff_text = generic_patch(DOC_PATH)
    plan = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
        evidence=make_evidence(changed, status, diff_text, affected_tests=[EXISTING_TEST]),
    )
    assert plan["allowed"] is False
    assert "no changed path belongs to declared low-risk class" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_unverified_equal_or_mismatched_revisions() -> None:
    changed, status, diff_text, old_sources, new_sources = ui_scope()
    for base, tip in ((BASE, BASE), ("HEAD", TIP), ("not-a-sha", TIP), (BASE, "2" * 8)):
        plan = build_light(
            changed,
            risk_class="presentational-ui-text",
            diff_text=diff_text,
            status=status,
            evidence=make_evidence(changed, status, diff_text, base=base, tip=tip),
            base=base,
            tip=tip,
        )
        assert plan["allowed"] is False, (base, tip, plan)
        assert "two distinct verified base and tip" in plan["reason"]


def test_light_refuses_missing_or_mismatched_complete_diff_digest() -> None:
    changed, status, diff_text, _, _ = ui_scope()
    evidence = make_evidence(changed, status, diff_text)
    for bad_digest in (None, "", "0" * 64, "not-a-digest"):
        plan = build_light(
            changed,
            risk_class="presentational-ui-text",
            diff_text=diff_text,
            status=status,
            evidence=evidence,
            diff_digest=bad_digest,
        )
        assert plan["allowed"] is False, bad_digest
        assert "diff digest" in plan["reason"]
        assert plan["prescribed_mode"] == "full"


@pytest.mark.parametrize(
    "key",
    [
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
    ],
)
def test_light_requires_every_same_diff_evidence_and_review_marker(key: str) -> None:
    changed = [LOCAL_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    diff_text = line_patch(LOCAL_PATH, 2, 2, "    return 'old'", "    return 'new'") + generic_patch(EXISTING_TEST)
    evidence = make_evidence(changed, status, diff_text)
    evidence.pop(key)
    plan = build_light(
        changed,
        risk_class="local-non-shared-state-edit",
        diff_text=diff_text,
        status=status,
        old_sources={LOCAL_PATH: LOCAL_OLD},
        new_sources={LOCAL_PATH: LOCAL_NEW},
        evidence=evidence,
    )
    assert plan["allowed"] is False, plan
    assert key in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_requires_independent_author_and_approval_verdict() -> None:
    changed, status, diff_text, old_sources, new_sources = local_scope()
    same_author = make_evidence(
        changed, status, diff_text, author="same-person", reviewer="Same-Person"
    )
    plan = build_light(
        changed,
        risk_class="local-non-shared-state-edit",
        diff_text=diff_text,
        status=status,
        old_sources=old_sources,
        new_sources=new_sources,
        evidence=same_author,
    )
    assert plan["allowed"] is False
    assert "independent_review" in plan["missing_evidence"]

    for verdict in (None, "", "requested", "changes_requested", "none", "approved "):
        evidence = make_evidence(changed, status, diff_text, review_verdict=verdict)
        plan = build_light(
            changed,
            risk_class="local-non-shared-state-edit",
            diff_text=diff_text,
            status=status,
            old_sources=old_sources,
            new_sources=new_sources,
            evidence=evidence,
        )
        if verdict == "approved ":
            assert plan["allowed"] is True, plan
        else:
            assert plan["allowed"] is False, (verdict, plan)
            assert "review_verdict" in plan["missing_evidence"]

    for field in ("diff_id", "reviewed_diff_id"):
        evidence = make_evidence(
            changed, status, diff_text, **{field: "0" * 64}
        )
        plan = build_light(
            changed,
            risk_class="local-non-shared-state-edit",
            diff_text=diff_text,
            status=status,
            old_sources=old_sources,
            new_sources=new_sources,
            evidence=evidence,
        )
        assert plan["allowed"] is False
        assert field in plan["missing_evidence"]


@pytest.mark.parametrize(
    ("key", "replacement"),
    [
        pytest.param(
            "failure_reproduction",
            {"reference": REFERENCE, "outcome": "none"},
            id="failure-none",
        ),
        pytest.param(
            "failure_reproduction",
            {"reference": REFERENCE, "outcome": "failed"},
            id="failure-failed",
        ),
        pytest.param(
            "failure_reproduction",
            {"reference": "no/such/file.log", "outcome": "reproduced_before_fix"},
            id="failure-missing-reference",
        ),
        pytest.param(
            "failure_reproduction",
            {"reference": "none", "outcome": "reproduced_before_fix"},
            id="failure-negative-reference",
        ),
        pytest.param(
            "smoke_verification",
            {"reference": REFERENCE, "outcome": "failed"},
            id="smoke-failed",
        ),
        pytest.param(
            "smoke_verification",
            {"reference": "no/such/smoke.log", "outcome": "passed"},
            id="smoke-missing-reference",
        ),
        pytest.param(
            "rollback_plan",
            {"reference": "none", "status": "available"},
            id="rollback-negative-reference",
        ),
        pytest.param(
            "rollback_plan",
            {"reference": "revert", "status": "unavailable"},
            id="rollback-unavailable",
        ),
        pytest.param(
            "full_regression_record",
            {"reference": "never", "status": "recorded"},
            id="full-regression-never-reference",
        ),
        pytest.param(
            "full_regression_record",
            {"reference": "batched", "status": "never"},
            id="full-regression-never-status",
        ),
        pytest.param(
            "author",
            "none",
            id="author-none",
        ),
        pytest.param(
            "reviewer",
            "unknown",
            id="reviewer-placeholder",
        ),
        pytest.param(
            "affected_tests",
            [],
            id="affected-tests-empty",
        ),
        pytest.param(
            "affected_tests",
            ["tests/unit/test_does_not_exist.py"],
            id="affected-test-nonexistent",
        ),
        pytest.param(
            "affected_tests",
            ["README.md"],
            id="affected-test-not-pytest",
        ),
    ],
)
def test_light_refuses_negative_or_nonexistent_evidence(
    key: str, replacement: object
) -> None:
    changed, status, diff_text, old_sources, new_sources = local_scope()
    evidence = make_evidence(
        changed, status, diff_text, **{key: replacement}
    )
    plan = build_light(
        changed,
        risk_class="local-non-shared-state-edit",
        diff_text=diff_text,
        status=status,
        old_sources=old_sources,
        new_sources=new_sources,
        evidence=evidence,
    )
    assert plan["allowed"] is False, (key, replacement, plan)
    assert key in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_emergency_recovery_uses_short_gate_and_same_evidence_bar() -> None:
    changed, status, diff_text, old_sources, new_sources = local_scope()
    plan = build_light(
        changed,
        risk_class="local-non-shared-state-edit",
        diff_text=diff_text,
        status=status,
        old_sources=old_sources,
        new_sources=new_sources,
        emergency_recovery=True,
    )
    assert plan["allowed"] is True, plan
    verification = plan["merge_verification"]
    assert verification["emergency_recovery"] is True
    assert verification["post_recovery_full_regression_required"] is True
    assert verification["full_regression_record"]["status"] == "recorded"
    assert verification["if_full_regression_red"] == "diagnose or roll back"

    for key, replacement in (
        ("failure_reproduction", {"reference": REFERENCE, "outcome": "none"}),
        ("rollback_plan", {"reference": "revert", "status": "unavailable"}),
        ("review_verdict", "none"),
    ):
        evidence = make_evidence(
            changed, status, diff_text, **{key: replacement}
        )
        refused = build_light(
            changed,
            risk_class="local-non-shared-state-edit",
            diff_text=diff_text,
            status=status,
            old_sources=old_sources,
            new_sources=new_sources,
            evidence=evidence,
            emergency_recovery=True,
        )
        assert refused["allowed"] is False
        assert key in refused["missing_evidence"]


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
    changed, status, diff_text, _, _ = ui_scope()
    digest = independent_digest(diff_text)
    identity = independent_identity(BASE, TIP, changed, status, digest)
    plan = build_light(
        changed,
        risk_class="presentational-ui-text",
        diff_text=diff_text,
        status=status,
        evidence=make_evidence(changed, status, diff_text),
    )
    assert plan["allowed"] is True, plan
    trace = plan["traceability"]
    assert trace["mode"] == "light"
    assert trace["base"] == BASE
    assert trace["tip"] == TIP
    assert trace["changed_paths"] == changed
    assert trace["risk_class"] == "presentational-ui-text"
    assert trace["risk_tier"] == "light"
    assert trace["classification_reasons"]
    assert trace["diff_digest"] == digest
    assert trace["diff_identity"] == identity

    for mode in ("targeted", "merge", "full"):
        other = gate.build_plan(mode, [EXISTING_TEST], changed_status={EXISTING_TEST: "M"})
        assert other["traceability"]["mode"] == mode
        assert other["traceability"]["base"] == "HEAD"
        assert other["traceability"]["tip"] == "HEAD"
        assert other["traceability"]["changed_paths"] == [EXISTING_TEST]
        assert len(other["traceability"]["diff_identity"]) == 64

    same = independent_identity(BASE, TIP, changed, status, digest)
    other_tip = independent_identity(BASE, "3" * 40, changed, status, digest)
    other_content = independent_identity(
        BASE, TIP, changed, status, independent_digest(diff_text + "\n")
    )
    assert len({same, other_tip, other_content}) == 3


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


def make_git_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    files = {
        PROVIDER_PATH: PROVIDER_OLD,
        EXISTING_TEST: "def test_old():\n    assert 1\n",
        "failure.log": "before fix: test failed\n",
        "smoke.log": "short smoke passed\n",
    }
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / PROVIDER_PATH).write_text(PROVIDER_NEW, encoding="utf-8")
    (repo / EXISTING_TEST).write_text(
        "def test_new():\n    assert 2\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "tip")
    tip_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, base_sha, tip_sha


def test_cli_light_accepts_real_git_scope_with_independent_digest(tmp_path: Path) -> None:
    repo, base_sha, tip_sha = make_git_repo(tmp_path)
    diff_text = _git(
        repo,
        "diff",
        "--binary",
        "--full-index",
        "--no-renames",
        "--unified=0",
        base_sha,
        tip_sha,
    ).stdout
    digest = independent_digest(diff_text)
    changed = [PROVIDER_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    identity = independent_identity(base_sha, tip_sha, changed, status, digest)
    proc = cli(
        "--mode",
        "light",
        "--root",
        str(repo),
        "--base",
        base_sha,
        "--tip",
        tip_sha,
        "--changed",
        *changed,
        "--risk-class",
        "provider-error-classification",
        "--diff-id",
        identity,
        "--reviewed-diff-id",
        identity,
        "--failure-reference",
        "failure.log",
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
        "--smoke-reference",
        "smoke.log",
        "--smoke-outcome",
        "passed",
        "--rollback-reference",
        "revert-commit",
        "--rollback-status",
        "available",
        "--full-regression-reference",
        "batch-2027",
        "--full-regression-status",
        "recorded",
    )
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is True, plan
    assert plan["traceability"]["base"] == base_sha
    assert plan["traceability"]["tip"] == tip_sha
    assert plan["traceability"]["diff_digest"] == digest
    assert plan["traceability"]["diff_identity"] == identity
    assert job_names(plan) == ["affected-tests"]


def test_cli_light_refuses_omitted_paths_in_real_git_diff(tmp_path: Path) -> None:
    repo, base_sha, tip_sha = make_git_repo(tmp_path)
    (repo / "core" / "state_service.py").write_text("STATE = 1\n", encoding="utf-8")
    (repo / "tests" / "unit" / "test_added.py").write_text(
        "def test_added():\n    pass\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "tip with state and added test")
    tip_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    proc = cli(
        "--mode",
        "light",
        "--root",
        str(repo),
        "--base",
        base_sha,
        "--tip",
        tip_sha,
        "--changed",
        PROVIDER_PATH,
        "--risk-class",
        "provider-error-classification",
        "--affected-test",
        "tests/unit/test_added.py",
    )
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is False, plan
    assert "omitted changed path" in plan["reason"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_cli_light_refuses_nonexistent_equal_and_non_ancestor_revisions(
    tmp_path: Path,
) -> None:
    repo, base_sha, tip_sha = make_git_repo(tmp_path)
    for base_arg, tip_arg in (
        (base_sha, tip_sha + "dead"),
        (base_sha, base_sha),
        (tip_sha, base_sha),
    ):
        proc = cli(
            "--mode",
            "light",
            "--root",
            str(repo),
            "--base",
            base_arg,
            "--tip",
            tip_arg,
            "--changed",
            PROVIDER_PATH,
            "--risk-class",
            "provider-error-classification",
        )
        assert proc.returncode == 0, proc.stderr
        plan = json.loads(proc.stdout)
        assert plan["allowed"] is False, (base_arg, tip_arg, plan)
        assert plan["prescribed_mode"] == "full"
        assert plan["jobs"] == []


def test_cli_light_refuses_invalid_evidence(tmp_path: Path) -> None:
    repo, base_sha, tip_sha = make_git_repo(tmp_path)
    diff_text = _git(
        repo,
        "diff",
        "--binary",
        "--full-index",
        "--no-renames",
        "--unified=0",
        base_sha,
        tip_sha,
    ).stdout
    digest = independent_digest(diff_text)
    changed = [PROVIDER_PATH, EXISTING_TEST]
    status = {path: "M" for path in changed}
    identity = independent_identity(base_sha, tip_sha, changed, status, digest)
    args = [
        "--mode",
        "light",
        "--root",
        str(repo),
        "--base",
        base_sha,
        "--tip",
        tip_sha,
        "--changed",
        *changed,
        "--risk-class",
        "provider-error-classification",
        "--diff-id",
        identity,
        "--reviewed-diff-id",
        identity,
        "--failure-reference",
        "failure.log",
        "--failure-outcome",
        "none",
        "--affected-test",
        EXISTING_TEST,
        "--author",
        "maker-a",
        "--reviewer",
        "reviewer-b",
        "--review-verdict",
        "approved",
        "--smoke-reference",
        "smoke.log",
        "--smoke-outcome",
        "failed",
        "--rollback-reference",
        "revert-commit",
        "--rollback-status",
        "unavailable",
        "--full-regression-reference",
        "never",
        "--full-regression-status",
        "never",
    ]
    proc = cli(*args)
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is False, plan
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_cli_merge_and_full_do_not_require_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    proc = cli("--mode", "merge", "--changed", "core/ai_router.py")
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["allowed"] is True
    assert job_names(plan) == ["python-tree"]
