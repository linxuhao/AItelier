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

PROVIDER_PATH = "core/ai_router.py"
QUOTA_PATH = "core/llm_quota.py"
UI_PATH = "web/src/app.css"
LOCAL_PATH = "cli/completer.py"
DOC_PATH = "docs/release-checks.md"
TEMPLATE_PATH = "templates/agent_prompt.md"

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
QUOTA_OLD = "def is_quota_exhausted(err):\n    return False\n"
QUOTA_NEW = "def is_quota_exhausted(err):\n    return bool(str(err).strip())\n"
QUOTA_REGEX_OLD = (
    "import re\n"
    "_SPEND_LIMIT_RE = re.compile(\"old\")\n"
    "def is_quota_exhausted(err):\n"
    "    return False\n"
)
QUOTA_REGEX_NEW = (
    "import re\n"
    "_SPEND_LIMIT_RE = re.compile(\"new\", re.IGNORECASE)\n"
    "def is_quota_exhausted(err):\n"
    "    return False\n"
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
TEST_OLD = "def test_old():\n    assert 1\n"
TEST_NEW = "def test_new():\n    assert 2\n"

LIGHT_ROLES = (
    "failure_reproduction",
    "smoke_verification",
    "review",
    "rollback_plan",
    "full_regression_record",
)
ROLE_DEFAULTS = {
    "failure_reproduction": {
        "role": "failure_reproduction",
        "outcome": "reproduced_before_fix",
        "reference": "retained/failure-reproduction.log",
    },
    "smoke_verification": {
        "role": "smoke_verification",
        "outcome": "passed",
        "reference": "retained/smoke.log",
    },
    "review": {
        "role": "review",
        "outcome": "approved",
        "author": "maker-a",
        "reviewer": "reviewer-b",
        "reference": "retained/review.md",
    },
    "rollback_plan": {
        "role": "rollback_plan",
        "outcome": "available",
        "reference": "retained/rollback-plan.txt",
    },
    "full_regression_record": {
        "role": "full_regression_record",
        "outcome": "deferred",
        "reference": "retained/full-regression-batch.json",
    },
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
    base = {
        PROVIDER_PATH: PROVIDER_OLD,
        QUOTA_PATH: QUOTA_OLD,
        UI_PATH: "a { color: black; }\n",
        LOCAL_PATH: LOCAL_OLD,
        EXISTING_TEST: TEST_OLD,
    }
    scopes = {
        "provider": make_repo(
            root / "provider",
            {PROVIDER_PATH: PROVIDER_OLD, EXISTING_TEST: TEST_OLD},
            {PROVIDER_PATH: PROVIDER_NEW, EXISTING_TEST: TEST_NEW},
        ),
        "quota": make_repo(
            root / "quota",
            {QUOTA_PATH: QUOTA_OLD, EXISTING_TEST: TEST_OLD},
            {QUOTA_PATH: QUOTA_NEW, EXISTING_TEST: TEST_NEW},
        ),
        "quota_regex": make_repo(
            root / "quota_regex",
            {QUOTA_PATH: QUOTA_REGEX_OLD, EXISTING_TEST: TEST_OLD},
            {QUOTA_PATH: QUOTA_REGEX_NEW, EXISTING_TEST: TEST_NEW},
        ),
        "ui": make_repo(
            root / "ui",
            {UI_PATH: "a { color: black; }\n", EXISTING_TEST: TEST_OLD},
            {UI_PATH: "a { color: white; }\n", EXISTING_TEST: TEST_NEW},
        ),
        "local": make_repo(
            root / "local",
            {LOCAL_PATH: LOCAL_OLD, EXISTING_TEST: TEST_OLD},
            {LOCAL_PATH: LOCAL_NEW, EXISTING_TEST: TEST_NEW},
        ),
    }
    assert base  # keep fixture dict explicit
    return scopes


def make_evidence(
    tmp_path: Path,
    identity: str,
    *,
    records: dict[str, dict] | None = None,
    raw_text: dict[str, str] | None = None,
    reuse: dict[str, str] | None = None,
    refs: dict[str, str] | None = None,
    outcomes: dict[str, str | None] | None = None,
) -> tuple[dict, dict[str, Path]]:
    records = records or {}
    raw_text = raw_text or {}
    reuse = reuse or {}
    refs = refs or {}
    outcomes = outcomes or {}
    tmp_path.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    defaults = {
        "failure_reproduction": "reproduced_before_fix",
        "smoke_verification": "passed",
        "review": "approved",
        "rollback_plan": "available",
        "full_regression_record": "deferred",
    }
    for role in LIGHT_ROLES:
        if role in reuse:
            paths[role] = paths[reuse[role]]
            continue
        path = tmp_path / f"record-{role}.json"
        if role in raw_text:
            path.write_text(raw_text[role], encoding="utf-8")
        else:
            record = {
                "role": role,
                "diff_id": identity,
                **{k: v for k, v in ROLE_DEFAULTS[role].items() if k != "role"},
                **records.get(role, {}),
            }
            if role == "full_regression_record" and "binding" not in records.get(
                role, {}
            ):
                record["binding"] = identity
            path.write_text(json.dumps(record), encoding="utf-8")
        paths[role] = path

    def entry(role: str) -> dict:
        ref = refs.get(role, str(paths[role]))
        outcome = outcomes.get(role, defaults[role])
        return {"reference": ref, "outcome": outcome}

    evidence = {
        "diff_id": identity,
        "failure_reproduction": entry("failure_reproduction"),
        "affected_tests": [EXISTING_TEST],
        "review": entry("review"),
        "smoke_verification": entry("smoke_verification"),
        "rollback_plan": entry("rollback_plan"),
        "full_regression_record": entry("full_regression_record"),
    }
    return evidence, paths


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
        evidence, _ = make_evidence(tmp_path, scope["identity"])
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
        pytest.param("provider", "provider-error-classification", id="provider-ai-router"),
        pytest.param("quota", "provider-error-classification", id="provider-quota"),
        pytest.param("quota_regex", "provider-error-classification", id="provider-regex-const"),
        pytest.param("ui", "presentational-ui-text", id="presentational-css"),
        pytest.param("local", "local-non-shared-state-edit", id="local-completer"),
    ],
)
def test_light_accepts_provably_pure_low_risk_classes(
    light_scopes: dict[str, dict], scope_name: str, risk_class: str, tmp_path: Path
) -> None:
    scope = light_scopes[scope_name]
    plan = build_light(scope, risk_class=risk_class, tmp_path=tmp_path)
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
    assert plan["merge_verification"]["full_regression_record"]["outcome"] == "deferred"


def test_light_allows_non_executable_doc_auxiliary_but_not_templates(
    tmp_path: Path,
) -> None:
    scope = make_repo(
        tmp_path / "docs_repo",
        {UI_PATH: "a { color: black; }\n", DOC_PATH: "old\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "a { color: white; }\n", DOC_PATH: "new\n", EXISTING_TEST: TEST_NEW},
    )
    plan = build_light(
        scope, risk_class="presentational-ui-text", tmp_path=tmp_path
    )
    assert plan["allowed"] is True, plan
    assert DOC_PATH not in plan["jobs"][0]["argv"]

    template_scope = make_repo(
        tmp_path / "template_repo",
        {UI_PATH: "a { color: black; }\n", TEMPLATE_PATH: "old\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "a { color: white; }\n", TEMPLATE_PATH: "new\n", EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", template_scope["identity"])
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
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    plan = build_light(
        scope,
        changed_paths=[UI_PATH, EXISTING_TEST, leading],
        risk_class="presentational-ui-text",
        evidence=evidence,
    )
    assert plan["allowed"] is False
    assert "canonical" in plan["reason"] or "complete unfiltered" in plan["reason"]
    assert plan["prescribed_mode"] == "full"

    # Declaring only the ordinary path must also fail closed on exact Git names.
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
        evidence, _ = make_evidence(tmp_path / f"ev_{index}", scope["identity"])
        plan = build_light(
            scope, risk_class="presentational-ui-text", evidence=evidence
        )
        assert plan["allowed"] is False, (extra, plan)
        assert extra in plan["reason"]
        assert plan["prescribed_mode"] == "full"


def test_light_refuses_shared_state_call_reset_endpoint_cooldowns(
    tmp_path: Path,
) -> None:
    mutated = (
        "def _is_spent_credit(err):\n"
        "    return reset_endpoint_cooldowns()\n"
        "\n"
        "def _failover():\n"
        "    return True\n"
    )
    scope = make_repo(
        tmp_path / "reset_repo",
        {PROVIDER_PATH: PROVIDER_OLD, EXISTING_TEST: TEST_OLD},
        {PROVIDER_PATH: mutated, EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    plan = build_light(
        scope, risk_class="provider-error-classification", evidence=evidence
    )
    assert plan["allowed"] is False, plan
    assert "reset_endpoint_cooldowns" in plan["reason"]
    assert "non-pure helper" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_shared_state_call_flash_state_clear(tmp_path: Path) -> None:
    mutated = (
        "def _get_bottom_toolbar():\n"
        "    flash_state.clear()\n"
        "    return 'old'\n"
        "\n"
        "flash_state = None\n"
    )
    scope = make_repo(
        tmp_path / "clear_repo",
        {LOCAL_PATH: LOCAL_OLD, EXISTING_TEST: TEST_OLD},
        {LOCAL_PATH: mutated, EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    plan = build_light(
        scope, risk_class="local-non-shared-state-edit", evidence=evidence
    )
    assert plan["allowed"] is False, plan
    assert "clear" in plan["reason"]
    assert "non-pure method" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


@pytest.mark.parametrize(
    "mutated_body",
    [
        pytest.param("    flash_state.x = 1\n    return 'old'\n", id="attribute-assign"),
        pytest.param("    flash_state['x'] = 1\n    return 'old'\n", id="subscript-assign"),
        pytest.param("    def inner():\n        return 1\n    return inner()\n", id="nested-def"),
        pytest.param("    global flash_state\n    flash_state = {}\n    return 'old'\n", id="global-write"),
        pytest.param("    return open('/tmp/x').read()\n", id="file-call"),
        pytest.param("    return __import__('os').system('x')\n", id="import-call"),
        pytest.param(
            "    parts = []\n    parts = flash_state\n    parts.append('x')\n    return 'old'\n",
            id="local-container-alias-to-shared-state",
        ),
        pytest.param(
            "    str = reset_endpoint_cooldowns\n    return str('x')\n",
            id="shadow-pure-call-name",
        ),
    ],
)
def test_light_refuses_other_side_effectful_edits_inside_allowed_symbol(
    tmp_path: Path, mutated_body: str
) -> None:
    mutated = f"def _get_bottom_toolbar():\n{mutated_body}\nflash_state = None\n"
    scope = make_repo(
        tmp_path / "mut_repo",
        {LOCAL_PATH: LOCAL_OLD, EXISTING_TEST: TEST_OLD},
        {LOCAL_PATH: mutated, EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    plan = build_light(
        scope, risk_class="local-non-shared-state-edit", evidence=evidence
    )
    assert plan["allowed"] is False, plan
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_historical_failover_policy_edit_inside_allowed_file(
    tmp_path: Path,
) -> None:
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
    scope = make_repo(
        tmp_path / "history_repo",
        {PROVIDER_PATH: old, EXISTING_TEST: TEST_OLD},
        {PROVIDER_PATH: new, EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    plan = build_light(
        scope, risk_class="provider-error-classification", evidence=evidence
    )
    assert plan["allowed"] is False
    assert "outside the allowed symbols" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_disallowed_edit_inside_allowed_python_file_symbol_gap(
    tmp_path: Path,
) -> None:
    new = PROVIDER_NEW.replace("    return True\n", "    return False\n")
    scope = make_repo(
        tmp_path / "gap_repo",
        {PROVIDER_PATH: PROVIDER_OLD, EXISTING_TEST: TEST_OLD},
        {PROVIDER_PATH: new, EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    plan = build_light(
        scope, risk_class="provider-error-classification", evidence=evidence
    )
    assert plan["allowed"] is False
    assert "outside the allowed symbols" in plan["reason"]


def test_light_refuses_forbidden_added_css_tokens(tmp_path: Path) -> None:
    scope = make_repo(
        tmp_path / "css_repo",
        {UI_PATH: "a { color: black; }\n", EXISTING_TEST: TEST_OLD},
        {UI_PATH: "@import url(evil.css);\n", EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    plan = build_light(scope, risk_class="presentational-ui-text", evidence=evidence)
    assert plan["allowed"] is False
    assert "disallowed token" in plan["reason"]


def test_light_ignores_caller_source_overrides_and_uses_commit_blobs(
    tmp_path: Path,
) -> None:
    # Real tip touches a disallowed symbol (_failover); the caller tries to
    # supply an unrelated old blob covering that line.
    new = PROVIDER_NEW.replace("    return True\n", "    return False\n")
    scope = make_repo(
        tmp_path / "override_repo",
        {PROVIDER_PATH: PROVIDER_OLD, EXISTING_TEST: TEST_OLD},
        {PROVIDER_PATH: new, EXISTING_TEST: TEST_NEW},
    )
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
    fake_old = PROVIDER_NEW
    fake_new = PROVIDER_NEW
    plan = gate.build_plan(
        "light",
        scope["changed_paths"],
        root=scope["repo"],
        base=scope["base"],
        tip=scope["tip"],
        old_sources={PROVIDER_PATH: fake_old, EXISTING_TEST: TEST_OLD},
        new_sources={PROVIDER_PATH: fake_new, EXISTING_TEST: TEST_NEW},
        risk_class="provider-error-classification",
        evidence=evidence,
    )
    assert plan["allowed"] is False, plan
    assert "outside the allowed symbols" in plan["reason"]


def test_light_refuses_fabricated_revisions_and_inconsistent_scope(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, _ = make_evidence(tmp_path, scope["identity"])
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
    scope = make_repo(
        tmp_path / "high_repo",
        {path: "old\n"},
        {path: "new\n"},
    )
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
    evidence, _ = make_evidence(tmp_path, scope["identity"])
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
    evidence, _ = make_evidence(tmp_path / "ev", scope["identity"])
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
    assert empty["prescribed_mode"] == "full"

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
    evidence, _ = make_evidence(tmp_path, scope["identity"])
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
    evidence_added, _ = make_evidence(tmp_path / "ev2", added_scope["identity"])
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
    evidence, _ = make_evidence(tmp_path, scope["identity"])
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
    assert PROVIDER_PATH in mismatch["reason"]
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
    scope = light_scopes["local"]
    evidence, _ = make_evidence(tmp_path, scope["identity"])
    evidence.pop(key)
    plan = build_light(
        scope, risk_class="local-non-shared-state-edit", evidence=evidence
    )
    assert plan["allowed"] is False, plan
    assert key in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


@pytest.mark.parametrize(
    ("role", "mutator"),
    [
        pytest.param(
            "failure_reproduction",
            lambda p, i: make_evidence(
                p, i, records={"failure_reproduction": {"diff_id": "0" * 64}}
            ),
            id="failure-wrong-diff-binding",
        ),
        pytest.param(
            "failure_reproduction",
            lambda p, i: make_evidence(
                p, i, records={"failure_reproduction": {"outcome": "none"}}
            ),
            id="failure-negative-record-outcome",
        ),
        pytest.param(
            "failure_reproduction",
            lambda p, i: make_evidence(
                p, i, outcomes={"failure_reproduction": "failed"}
            ),
            id="failure-failed-evidence-outcome",
        ),
        pytest.param(
            "failure_reproduction",
            lambda p, i: make_evidence(
                p, i, raw_text={"failure_reproduction": "this is a README, not JSON\n"}
            ),
            id="failure-non-json-readme",
        ),
        pytest.param(
            "failure_reproduction",
            lambda p, i: make_evidence(
                p, i, refs={"failure_reproduction": str(p / "missing.json")}
            ),
            id="failure-missing-file",
        ),
        pytest.param(
            "smoke_verification",
            lambda p, i: make_evidence(
                p, i, records={"smoke_verification": {"outcome": "failed"}}
            ),
            id="smoke-failed-record",
        ),
        pytest.param(
            "smoke_verification",
            lambda p, i: make_evidence(
                p, i, raw_text={"smoke_verification": "plain text\n"}
            ),
            id="smoke-non-json",
        ),
        pytest.param(
            "review",
            lambda p, i: make_evidence(
                p, i, records={"review": {"outcome": "changes_requested"}}
            ),
            id="review-not-approved",
        ),
        pytest.param(
            "review",
            lambda p, i: make_evidence(
                p, i, records={"review": {"author": "same", "reviewer": "Same"}}
            ),
            id="review-same-author",
        ),
        pytest.param(
            "review",
            lambda p, i: make_evidence(
                p, i, records={"review": {"author": "none"}}
            ),
            id="review-negative-author",
        ),
        pytest.param(
            "review",
            lambda p, i: make_evidence(
                p, i, records={"review": {"diff_id": "f" * 64}}
            ),
            id="review-wrong-diff-binding",
        ),
        pytest.param(
            "rollback_plan",
            lambda p, i: make_evidence(
                p, i, records={"rollback_plan": {"outcome": "unavailable"}}
            ),
            id="rollback-unavailable",
        ),
        pytest.param(
            "rollback_plan",
            lambda p, i: make_evidence(
                p, i, refs={"rollback_plan": str(p / "no-such-rollback.json")}
            ),
            id="rollback-missing-file",
        ),
        pytest.param(
            "full_regression_record",
            lambda p, i: make_evidence(
                p, i, records={"full_regression_record": {"outcome": "never"}}
            ),
            id="full-regression-never",
        ),
        pytest.param(
            "full_regression_record",
            lambda p, i: make_evidence(
                p,
                i,
                records={"full_regression_record": {"binding": "wrong"}},
            ),
            id="deferred-full-regression-missing-binding",
        ),
        pytest.param(
            "full_regression_record",
            lambda p, i: make_evidence(
                p, i, refs={"full_regression_record": str(p / "missing.json")}
            ),
            id="full-regression-missing-file",
        ),
    ],
)
def test_light_refuses_invalid_or_unverifiable_evidence_records(
    light_scopes: dict[str, dict], tmp_path: Path, role: str, mutator
) -> None:
    scope = light_scopes["local"]
    evidence, _ = mutator(tmp_path, scope["identity"])
    plan = build_light(
        scope, risk_class="local-non-shared-state-edit", evidence=evidence
    )
    assert plan["allowed"] is False, (role, plan)
    assert role in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"
    assert plan["jobs"] == []


def test_light_refuses_reused_record_file_for_distinct_roles(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    evidence, paths = make_evidence(
        tmp_path,
        scope["identity"],
        reuse={"smoke_verification": "failure_reproduction"},
    )
    assert paths["smoke_verification"] == paths["failure_reproduction"]
    plan = build_light(
        scope, risk_class="presentational-ui-text", evidence=evidence
    )
    assert plan["allowed"] is False
    assert "smoke_verification" in plan["missing_evidence"]
    assert "reused" in plan["reason"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_readme_as_both_failure_and_smoke_evidence(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    readme = str(ROOT / "README.md")
    evidence, _ = make_evidence(
        tmp_path,
        scope["identity"],
        refs={
            "failure_reproduction": readme,
            "smoke_verification": readme,
            "rollback_plan": str(tmp_path / "no-rollback.json"),
            "full_regression_record": str(tmp_path / "no-full.json"),
        },
    )
    evidence["review"]["reference"] = readme
    plan = build_light(
        scope,
        risk_class="presentational-ui-text",
        evidence=evidence,
        emergency_recovery=True,
    )
    assert plan["allowed"] is False, plan
    for role in (
        "failure_reproduction",
        "smoke_verification",
        "review",
        "rollback_plan",
        "full_regression_record",
    ):
        assert role in plan["missing_evidence"]
    assert plan["prescribed_mode"] == "full"


def test_light_refuses_affected_test_bypass(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["ui"]
    for fake in ("tests/unit/test_does_not_exist.py", "README.md"):
        evidence, _ = make_evidence(tmp_path, scope["identity"])
        evidence["affected_tests"] = [fake]
        plan = build_light(
            scope, risk_class="presentational-ui-text", evidence=evidence
        )
        assert plan["allowed"] is False, (fake, plan)
        assert "affected_tests" in plan["missing_evidence"]


def test_light_emergency_recovery_requires_same_valid_records(
    light_scopes: dict[str, dict], tmp_path: Path
) -> None:
    scope = light_scopes["local"]
    plan = build_light(
        scope,
        risk_class="local-non-shared-state-edit",
        tmp_path=tmp_path,
        emergency_recovery=True,
    )
    assert plan["allowed"] is True, plan
    verification = plan["merge_verification"]
    assert verification["emergency_recovery"] is True
    assert verification["post_recovery_full_regression_required"] is True
    assert verification["if_full_regression_red"] == "diagnose or roll back"
    assert verification["full_regression_record"]["outcome"] == "deferred"

    evidence, _ = make_evidence(
        tmp_path / "bad",
        scope["identity"],
        records={"rollback_plan": {"outcome": "unavailable"}},
    )
    refused = build_light(
        scope,
        risk_class="local-non-shared-state-edit",
        evidence=evidence,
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
    assert "diff_digest" not in targeted["traceability"]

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
    plan = build_light(
        scope,
        risk_class="presentational-ui-text",
        tmp_path=tmp_path,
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
    evidence, paths = make_evidence(tmp_path, scope["identity"])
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
        str(paths["failure_reproduction"]),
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
        str(paths["review"]),
        "--review-outcome",
        "approved",
        "--smoke-reference",
        str(paths["smoke_verification"]),
        "--smoke-outcome",
        "passed",
        "--rollback-reference",
        str(paths["rollback_plan"]),
        "--rollback-status",
        "available",
        "--full-regression-reference",
        str(paths["full_regression_record"]),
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
        PROVIDER_PATH,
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
    evidence, paths = make_evidence(
        tmp_path,
        scope["identity"],
        records={"failure_reproduction": {"outcome": "none"}},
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
        str(paths["failure_reproduction"]),
        "--failure-outcome",
        "reproduced_before_fix",
        "--affected-test",
        EXISTING_TEST,
        "--review-reference",
        str(paths["review"]),
        "--review-outcome",
        "approved",
        "--smoke-reference",
        str(paths["smoke_verification"]),
        "--smoke-outcome",
        "passed",
        "--rollback-reference",
        str(paths["rollback_plan"]),
        "--rollback-outcome",
        "available",
        "--full-regression-reference",
        str(paths["full_regression_record"]),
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
