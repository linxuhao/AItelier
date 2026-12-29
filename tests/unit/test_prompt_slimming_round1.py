"""Prompt slimming round 1 acceptance checks.

Verifies:
- guide://browser-playtest resolves via guide_section, state_graph_help and MCP
  state_graph_read(get_driver_guide_section), is parseable/readable, and holds
  every migrated sentence declared in integrations/dsh-driver/prompt-split.json.
- Resident integrations/dsh-driver/state.md no longer carries the long Godot
  web-canvas manual, keeps the trigger, pointer and hard guardrails, and
  integrations/dsh-director/director.md stays independent.
- Cross-project startup and post-compact recovery carry the slim resident
  protocol and guide://browser-playtest index address without duplication or loss.
- Private notebook wording in guide://two-inboxes-and-your-private-notebook is
  consistent with the engine and free of the stale informational-progress claim.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api import authz
from api.dsh_driver_routers import manager, router
from api.state_graph_routers import get_service
from api.state_only import create_app
from core.drivers import DriverRegistry
from core.state_commands import execute
from core.state_database import StateDatabase
from core.state_driver_guide import (
    GUIDE_SECTIONS,
    STATE_DRIVER_GUIDE,
    STATE_DRIVER_GUIDE_INDEX,
    guide_index_addresses,
    guide_section,
)
from core.state_driver_index import INFORMATIONAL_CLOSED
from core.state_graph import StateGraphError
from core.state_service import StateService
from tests.support import state_template

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVER_DIR = REPO_ROOT / "integrations" / "dsh-driver"
DIRECTOR_DIR = REPO_ROOT / "integrations" / "dsh-director"


def _flatten(text: str) -> str:
    return " ".join(text.split())


def test_browser_playtest_guide_section_is_served_readable_and_holds_all_migrated_sentences(tmp_path):
    assert "browser-playtest" in GUIDE_SECTIONS
    assert "guide://browser-playtest" in guide_index_addresses()
    assert "guide://browser-playtest" in STATE_DRIVER_GUIDE_INDEX

    direct = guide_section("guide://browser-playtest")
    assert direct["address"] == "guide://browser-playtest"
    assert direct["heading"] == "Browser playtest"
    assert direct["text"].startswith("## Browser playtest")

    # Verify over the live MCP surface too (state_graph_help + get_driver_guide_section).
    app = create_app(str(tmp_path / "state.sqlite"), "x" * 40)
    with TestClient(app) as client:
        headers = {
            "Authorization": "Bearer " + "x" * 40,
            "Accept": "application/json, text/event-stream",
        }
        help_resp = client.post("/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "state_graph_help", "arguments": {}},
        }, headers=headers).json()["result"]
        assert not help_resp.get("isError"), help_resp
        help_body = json.loads(help_resp["content"][0]["text"])
        assert "guide://browser-playtest" in help_body["driver_guide_sections"]
        assert "guide://browser-playtest" in help_body["driver_guide"]

        fetched = client.post("/mcp/", json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "state_graph_read", "arguments": {
                "action": "get_driver_guide_section",
                "arguments": {"address": "guide://browser-playtest"},
            }},
        }, headers=headers).json()["result"]
        assert not fetched.get("isError"), fetched
        served = json.loads(fetched["content"][0]["text"])["result"]
        assert served == direct

    # Every migrated sentence listed in prompt-split.json lives in the served guide section
    # and no longer appears in resident state.md.
    spec = json.loads((DRIVER_DIR / "prompt-split.json").read_text("utf-8"))
    migrations = spec["moved_to_guide"]["driver"]
    playtest = next(m for m in migrations if m["destination"] == "guide://browser-playtest")
    assert len(playtest["sentences"]) >= 8

    served_flat = _flatten(served["text"])
    state_flat = _flatten((DRIVER_DIR / "state.md").read_text("utf-8"))
    director_text = (DIRECTOR_DIR / "director.md").read_text("utf-8")

    for sentence in playtest["sentences"]:
        assert sentence in served_flat, f"missing from served guide://browser-playtest: {sentence}"
        assert sentence not in state_flat, f"still in resident state.md: {sentence}"
        assert sentence not in director_text, f"leaked into generic director.md: {sentence}"

    # Resident state.md keeps trigger, pointer and hard guardrails, without the long manual.
    assert "guide://browser-playtest" in state_flat
    for guardrail in (
        "Godot web-canvas playtest",
        "one session per attempt",
        "one client at a time",
        "IndexedDB /userfs",
        "attempt evidence dir",
        "clean-pwmcp.sh",
        "keeps game saves, refuses while a session is active, never touches attempt_reports",
        "hand the playtest to another driver",
    ):
        assert guardrail in state_flat, f"missing guardrail in state.md: {guardrail}"
    for manual_detail in (
        "browser_run_code_unsafe",
        "newCDPSession",
        "Input.imeSetComposition",
        "mouse_click_xy",
        "click-log.jsonl",
        "tesseract/OCR",
        "127.0.0.1:8931",
    ):
        assert manual_detail not in state_flat, f"manual detail left in state.md: {manual_detail}"
    assert "guide://browser-playtest" not in director_text


def test_cross_project_startup_and_postcompact_carry_slim_protocol_without_duplication(tmp_path, state_db_copy, monkeypatch):
    db = StateDatabase(state_db_copy(state_template.state_registry, tmp_path / "state.sqlite"))
    owner = StateService(db, actor="fixture", project_read_trusted=True)
    owner.create_project("project-non-godot", "Non-Godot project")
    owner.create_project("project-web-game", "Web game project")
    registry = DriverRegistry(db, "test-only-pepper-not-a-production-secret")
    registry.register("ada", "ada", actor="test")
    for project_id in ("project-non-godot", "project-web-game"):
        registry.set_membership(project_id, "ada", "member", 0, "fixture", actor="test")
    service = StateService(db, actor="driver:ada", driver_id="ada", project_read_trusted=True)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[manager] = lambda: SimpleNamespace(
        get=lambda _pid: {"driver_id": "ada"}
    )
    app.dependency_overrides[get_service] = lambda: service
    app.dependency_overrides[authz.require_reader] = lambda: None
    app.dependency_overrides[authz.require_writer] = lambda: None
    monkeypatch.setattr(authz, "request_identity", lambda _: SimpleNamespace(driver_id="ada"))

    state_md = (DRIVER_DIR / "state.md").read_text("utf-8")
    with TestClient(app) as client:
        for project_id in ("project-non-godot", "project-web-game"):
            resp = client.get(f"/api/dsh-drivers/{project_id}/context")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            driver_skill = body["driver_skill"]
            assert driver_skill == STATE_DRIVER_GUIDE_INDEX
            # Startup/post-compact guide index advertises guide://browser-playtest without injecting the manual.
            assert "guide://browser-playtest" in driver_skill
            assert "browser_run_code_unsafe" not in driver_skill
            assert "newCDPSession" not in driver_skill
            # Combined resident protocol (guide index + state.md) carries no duplicate long manual.
            combined = driver_skill + "\n" + state_md
            assert combined.count("guide://browser-playtest") == 2  # once in guide index, once in state.md pointer
            assert "browser_run_code_unsafe" not in combined

    # Codex post-compact recovery hook projects the bounded guide index without injecting the manual body.
    hook_py = REPO_ROOT / ".codex" / "hooks" / "postcompact_driver_state.py"
    spec = importlib.util.spec_from_file_location("postcompact_slimming_check", hook_py)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    recovered = module._guide_sections(STATE_DRIVER_GUIDE_INDEX)
    assert "guide://" in recovered
    assert "start_external_attempt BEFORE dispatching workers" in recovered
    assert "browser_run_code_unsafe" not in recovered
    assert "newCDPSession" not in recovered


def test_private_notebook_guide_wording_matches_engine_behavior(tmp_path, state_db_copy):
    db = StateDatabase(state_db_copy(state_template.state_registry, tmp_path / "state.sqlite"))
    owner = StateService(db, actor="fixture", project_read_trusted=True)
    owner.create_project("alpha", "alpha")
    registry = DriverRegistry(db, "test-only-pepper-not-a-production-secret")
    registry.register("ada", "ada", actor="test")
    registry.set_membership("alpha", "ada", "member", 0, "fixture", actor="test")
    ada = StateService(db, actor="driver:ada", driver_id="ada", project_read_trusted=True)

    # Guide wording has no stale informational-default progress recommendation.
    section = guide_section("guide://two-inboxes-and-your-private-notebook")["text"]
    assert "Entries default to force=informational" not in section
    assert "(progress, drafts, to-do)" not in section
    assert 'force="informational" writes are refused' in section
    assert 'private notebook writes must name driver_id and force="in_force"' in section

    # Engine enforces informational refusal on project notebooks and accepts private rule writes
    # naming driver_id + force="in_force".
    with pytest.raises(StateGraphError) as refused:
        execute(ada, "write_driver_note_entry", {
            "project_id": "alpha", "assertion": "progress note", "body": "x",
            "director_identity": "ada", "force": "informational",
        }, allow_write=True)
    assert str(refused.value) == INFORMATIONAL_CLOSED

    private_rule = execute(ada, "write_driver_note_entry", {
        "driver_id": "ada", "assertion": "Always check guide://browser-playtest first",
        "body": "Private standing rule.", "director_identity": "ada", "force": "in_force",
    }, allow_write=True)
    assert private_rule["address"].startswith("dnote://ada/")
    assert private_rule["force"] == "in_force"
    assert "advice" not in private_rule


def test_design_binding_hints_are_factual_short_and_never_a_gate():
    state_md = _flatten((DRIVER_DIR / "state.md").read_text("utf-8"))
    worker_md = _flatten((DRIVER_DIR / "worker-state.md").read_text("utf-8"))
    issues = _flatten(guide_section("guide://issues-observations-are-not-nodes")["text"])
    design = _flatten(guide_section("guide://synchronize-design-when-inputs-change")["text"])
    for name, text in (("state.md", state_md), ("guide Issues", issues), ("guide design sync", design)):
        for phrase in ("binding_state", "no_design", "unbound", "bound", "design_guide",
                       "design_catalog", "bind_node_design", "claim/dispatch", "record why not",
                       "re-read the node revision; old acceptance is invalidated",
                       "never gate or block unrelated bugs or defects", "auto-bind",
                       "infer approval from chat", "retro-bind VERIFIED"):
            assert phrase in text, f"{name} missing design-binding hint: {phrase}"
    for name, text in (("guide Issues", issues), ("guide design sync", design)):
        for phrase in ("get_node.design", "get_design_bindings", "start_issue_work",
                       "design_context", "attempt"):
            assert phrase in text, f"{name} missing design-binding surface: {phrase}"
    assert "start_issue_work reply and get_node.design report binding_state" in state_md
    assert "Attempts freeze their binding snapshot" in state_md
    assert "get_attempt(attempt_id)" in worker_md and "call_tool" in worker_md
    assert "context.design_context is the frozen binding snapshot" in worker_md
    assert 'design_binding_state="unbound"' in worker_md
    assert "tell the director instead of assuming no design" in worker_md
    assert "never apply a newer baseline" in worker_md
    # The worker-state last-line guard stays last.
    lines = (DRIVER_DIR / "worker-state.md").read_text("utf-8").strip().splitlines()
    assert lines[-1] == "Run at most four test containers at a time (project rule)."
