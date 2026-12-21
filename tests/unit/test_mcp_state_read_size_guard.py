"""Bounded State DAG overview/summary reads and 128 KiB MCP response guard."""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from api import state_graph_tools
from core.state_commands import PUBLIC_READS, READ_REQUESTS, execute, is_public_read
from core.state_database import StateDatabase
from core.state_service import StateService

HOST_PATH = re.compile(r"(^|\s)/(home|Users|srv|opt|app|var)/")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _seed_project(tmp_path, pid: str = "big-proj", verified_count: int = 8, open_count: int = 4) -> StateService:
    svc = StateService(
        StateDatabase(str(tmp_path / f"{pid}.sqlite")),
        actor="size-guard-test",
        project_read_trusted=True,
    )
    svc.create_project(pid, "Large Test Project")
    svc.portfolio.bind_source(
        pid,
        "/home/somebody/.AItelier/projects/big-repo",
        "/home/somebody/.AItelier/projects/big-repo/.git",
        0,
    )
    svc.open_project(pid)

    nodes = []
    for i in range(verified_count):
        domain = "combat" if i % 2 == 0 else "world"
        facet = "design" if i % 2 == 0 else "content"
        nodes.append({
            "key": f"{domain}.done-{i:03d}",
            "goal": f"Completed node {i} " + ("x" * 400),
            "facet": facet,
            "acceptance": [{"id": "check", "kind": "test", "description": "passes"}],
        })
    for i in range(open_count):
        domain = "combat" if i % 2 == 0 else "ui"
        facet = "contract" if i % 2 == 0 else "test"
        nodes.append({
            "key": f"{domain}.open-{i:03d}",
            "goal": f"Open node {i} " + ("y" * 120),
            "facet": facet,
            "priority": open_count - i,
            "acceptance": [{"id": "check", "kind": "test", "description": "passes"}],
        })
    svc.store.add_nodes(pid, nodes)

    # Mark the done-* nodes as VERIFIED directly in the store for fast setup.
    with svc.store.transaction(write=True) as conn:
        for i in range(verified_count):
            domain = "combat" if i % 2 == 0 else "world"
            nk = f"{domain}.done-{i:03d}"
            stamp = f"2026-12-21T10:{i // 60:02d}:{i % 60:02d}Z"
            chash = conn.execute(
                "SELECT contract_hash FROM state_nodes WHERE project_id=? AND node_key=?",
                (pid, nk),
            ).fetchone()[0]
            conn.execute(
                "UPDATE state_nodes SET status='VERIFIED', verified_receipt=?, updated_at=? "
                "WHERE project_id=? AND node_key=?",
                (f"rcpt-{i:03d}", stamp, pid, nk),
            )
            conn.execute(
                "INSERT INTO state_attempts(attempt_id, project_id, node_key, node_revision, contract_hash, "
                "dependency_snapshot, context_json, request_key, request_hash, workflow, execution_project_id, "
                "status, created_at, updated_at, execution_kind) "
                "VALUES(?, ?, ?, 1, ?, '{}', '{}', ?, ?, 'dpe_default', ?, 'candidate', ?, ?, 'skillflow')",
                (f"att-done-{i:03d}", pid, nk, chash, f"rk-{i:03d}", f"rh-{i:03d}", f"exec-{i:03d}", stamp, stamp),
            )

    # Put a long hold on the first open node to verify compact hold truncation.
    svc.portfolio.set_hold(pid, "combat.open-000", True, 0, "H" * 450)
    return svc


def _register_mcp_state_tools(service: StateService) -> dict:
    tools: dict = {}

    def tool(name, kind, description):
        def decorate(fn):
            tools[name] = fn
            return fn
        return decorate

    class DummyMCP:
        def prompt(self, **kwargs):
            return lambda fn: fn

        def resource(self, *args, **kwargs):
            return lambda fn: fn

    state_graph_tools.register_state_tools(tool, DummyMCP(), service_factory=lambda: service)
    return tools


def test_project_summary_is_registered_and_public():
    assert "project_summary" in READ_REQUESTS
    assert "project_summary" in PUBLIC_READS
    assert is_public_read("project_summary") is True


def test_project_overview_default_is_backward_compatible(tmp_path):
    svc = _seed_project(tmp_path, verified_count=6, open_count=3)
    full = execute(svc, "project_overview", {"project_id": "big-proj"})
    assert len(full["nodes"]) == 9
    assert full["counts"] == {"VERIFIED": 6, "OPEN": 3}
    assert "nodes_omitted" not in full
    assert "next_after" not in full
    assert "node_hold" in full["nodes"][0]


def test_project_overview_filters_compact_and_keyset_pagination(tmp_path):
    svc = _seed_project(tmp_path, verified_count=6, open_count=5)

    # include_closed=False + compact=True keeps full counts while dropping closed nodes.
    open_only = execute(svc, "project_overview", {
        "project_id": "big-proj",
        "include_closed": False,
        "compact": True,
        "recent_closed_limit": 3,
    })
    assert open_only["counts"] == {"VERIFIED": 6, "OPEN": 5}
    assert open_only["nodes_total"] == 11
    assert open_only["nodes_matched"] == 5
    assert open_only["nodes_omitted"] == 6
    assert len(open_only["nodes"]) == 5
    assert all(n["status"] == "OPEN" for n in open_only["nodes"])
    # Compact drops redundant node_hold and truncates long hold reasons cleanly.
    held = next(n for n in open_only["nodes"] if n["node_key"] == "combat.open-000")
    assert "node_hold" not in held
    assert held["hold"]["held"] is True
    assert len(held["hold"]["reason"]) == 300
    assert held["hold"]["reason_truncated"] is True
    assert held["hold"]["reason_chars"] == 450
    # Recently closed sorted newest first.
    recent = open_only["recently_closed_nodes"]
    assert len(recent) == 3
    assert [r["node_key"] for r in recent] == ["world.done-005", "combat.done-004", "world.done-003"]

    # Domain & facet filter.
    combat_design = execute(svc, "project_overview", {
        "project_id": "big-proj",
        "domain": "combat",
        "facet": "design",
    })
    assert len(combat_design["nodes"]) == 3
    assert all(n["domain"] == "combat" and n["facet"] == "design" for n in combat_design["nodes"])

    # Keyset pagination walks every open node exactly once in node_key order.
    seen_keys = []
    after = ""
    while True:
        page = execute(svc, "project_overview", {
            "project_id": "big-proj",
            "include_closed": False,
            "after": after,
            "limit": 2,
        })
        seen_keys.extend(n["node_key"] for n in page["nodes"])
        if not page["truncated"]:
            assert page["next_after"] is None
            break
        assert page["next_after"] == page["nodes"][-1]["node_key"]
        after = page["next_after"]
    assert seen_keys == sorted(seen_keys)
    assert len(seen_keys) == 5


def test_project_summary_bounded_and_scrubs_anonymous_host_paths(tmp_path):
    svc = _seed_project(tmp_path, verified_count=8, open_count=5)

    writer_summary = execute(svc, "project_summary", {
        "project_id": "big-proj",
        "limit": 3,
        "recent_closed_limit": 2,
    })
    assert writer_summary["counts"] == {"VERIFIED": 8, "OPEN": 5}
    assert writer_summary["nodes_total"] == 13
    assert writer_summary["open_nodes_total"] == 5
    assert len(writer_summary["open_nodes"]) == 3
    assert writer_summary["open_truncated"] is True
    assert writer_summary["open_next_after"] == writer_summary["open_nodes"][-1]["node_key"]
    assert len(writer_summary["recently_closed_nodes"]) == 2
    assert writer_summary["domains"]["combat"]["total"] == 7
    assert writer_summary["domains"]["world"]["VERIFIED"] == 4
    assert writer_summary["source"]["repo_path"] == "/home/somebody/.AItelier/projects/big-repo"

    # Page 2 using open_after gets the remaining 2 open nodes.
    page2 = execute(svc, "project_summary", {
        "project_id": "big-proj",
        "open_after": writer_summary["open_next_after"],
        "limit": 3,
    })
    assert len(page2["open_nodes"]) == 2
    assert page2["open_truncated"] is False
    assert page2["open_next_after"] is None

    # Anonymous read keeps shape and counts but leaks no host path.
    svc.project_read_trusted = False
    anon_summary = execute(svc, "project_summary", {"project_id": "big-proj"})
    assert anon_summary["counts"] == {"VERIFIED": 8, "OPEN": 5}
    assert anon_summary["source"]["repo_path"] is None
    assert anon_summary["source"]["common_dir"] is None
    leaked = [s for s in _strings(anon_summary) if HOST_PATH.search(s)]
    assert leaked == [], f"anonymous project_summary leaked host path: {leaked}"


def test_mcp_state_graph_read_default_128kib_guard_and_narrowing_hints(tmp_path, monkeypatch):
    from mcp.server.fastmcp.exceptions import ToolError as MCPToolError

    assert state_graph_tools.DEFAULT_MCP_MAX_RESPONSE_BYTES == 128 * 1024
    monkeypatch.delenv(state_graph_tools.MCP_MAX_RESPONSE_BYTES_ENV, raising=False)
    assert state_graph_tools.mcp_max_response_bytes() == 128 * 1024

    # Seed enough closed nodes so full project_overview and get_graph both exceed
    # 128 KiB while project_summary and filtered project_overview fit easily under 128 KiB.
    svc = _seed_project(tmp_path, verified_count=190, open_count=4)
    tools = _register_mcp_state_tools(svc)

    with pytest.raises(MCPToolError) as exc_info:
        asyncio.run(tools["state_graph_read"]("project_overview", {"project_id": "big-proj"}))
    msg = str(exc_info.value)
    assert msg.startswith("response_too_large:")
    assert "project_overview" in msg
    assert "194 DAG nodes (190 closed, 4 non-closed)" in msg
    assert "project_summary" in msg
    assert "include_closed" in msg

    # get_graph also triggers the guard with targeted hints.
    with pytest.raises(MCPToolError) as graph_exc:
        asyncio.run(tools["state_graph_read"]("get_graph", {"project_id": "big-proj"}))
    assert str(graph_exc.value).startswith("response_too_large:")
    assert "project_summary" in str(graph_exc.value)
    assert "search_nodes" in str(graph_exc.value)

    # Bounded alternatives succeed cleanly under the default 128 KiB ceiling.
    summary_resp = asyncio.run(tools["state_graph_read"]("project_summary", {"project_id": "big-proj"}))
    assert summary_resp["result"]["nodes_total"] == 194
    assert len(summary_resp["result"]["open_nodes"]) == 4

    filtered_resp = asyncio.run(tools["state_graph_read"]("project_overview", {
        "project_id": "big-proj",
        "include_closed": False,
        "compact": True,
        "limit": 50,
    }))
    assert len(filtered_resp["result"]["nodes"]) == 4
    assert filtered_resp["result"]["counts"]["VERIFIED"] == 190

    # Setting env var to 0 disables the cap.
    monkeypatch.setenv(state_graph_tools.MCP_MAX_RESPONSE_BYTES_ENV, "0")
    full_resp = asyncio.run(tools["state_graph_read"]("project_overview", {"project_id": "big-proj"}))
    assert len(full_resp["result"]["nodes"]) == 194

    # Invalid / negative env values safely fall back to 128 KiB.
    monkeypatch.setenv(state_graph_tools.MCP_MAX_RESPONSE_BYTES_ENV, "not-a-number")
    assert state_graph_tools.mcp_max_response_bytes() == 128 * 1024
    monkeypatch.setenv(state_graph_tools.MCP_MAX_RESPONSE_BYTES_ENV, "-5")
    assert state_graph_tools.mcp_max_response_bytes() == 128 * 1024


def test_postcompact_hook_falls_back_on_response_too_large(monkeypatch):
    import importlib.util
    from pathlib import Path

    hook_py = Path(__file__).resolve().parents[2] / ".codex" / "hooks" / "postcompact_driver_state.py"
    spec = importlib.util.spec_from_file_location("postcompact_driver_state_fallback_test", hook_py)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.PROJECT_ID = "wuxia-myth"

    calls = []

    def fake_mcp_call(url, headers, name, arguments):
        calls.append((name, arguments))
        if name == "state_graph_read" and arguments["action"] == "get_driver_note":
            return {"project_id": "wuxia-myth", "revision": 1, "index": []}
        if name == "state_graph_read" and arguments["action"] == "project_overview":
            if arguments["arguments"] == {"project_id": "wuxia-myth"}:
                raise module.SourceUnavailable("state_graph_read response_too_large")
            assert arguments["arguments"] == {
                "project_id": "wuxia-myth",
                "include_closed": False,
                "compact": True,
                "limit": 200,
            }
            return {
                "event_seq": 999,
                "counts": {"VERIFIED": 1408, "OPEN": 1},
                "nodes": [
                    {"node_key": "combat.open-000", "status": "OPEN", "readiness": "ready", "next_action": "new_attempt"},
                ],
                "policy": {"multi_driver": "on", "claim_enforcement": "off", "review_independence": "off"},
                "self_reviewed_receipts": 0,
            }
        if name == "state_graph_help":
            return {"driver_guide": "guide", "operations": {}}
        if name == "state_graph_read" and arguments["action"] == "list_director_messages":
            return {"schema": {}, "result": {"project_id": "wuxia-myth", "items": [], "matched_total": 0, "has_more": False, "next_after": 0}}
        raise AssertionError(f"unexpected call: {name} {arguments}")

    monkeypatch.setattr(module, "_authorized_connection", lambda: ("http://127.0.0.1:4444/mcp", {}))
    monkeypatch.setattr(module, "_mcp_call", fake_mcp_call)

    _, overview, _, _, _ = module._read_sources()
    summary = module._frontier_summary(overview)
    assert '"VERIFIED":1408' in summary
    assert '"OPEN":1' in summary
    assert "combat.open-000" in summary
    overview_calls = [args for name, args in calls if name == "state_graph_read" and args["action"] == "project_overview"]
    assert len(overview_calls) == 2
