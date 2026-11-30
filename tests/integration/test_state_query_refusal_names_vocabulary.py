"""A refused State query names the action AND the registered read vocabulary.

Criterion `refusal-names-action-and-vocabulary`; issue
`iss-7118494f06d642fd`.

Measured on the live backend: 14 of 37 refusals on
`POST /api/state/query/{action}` named an action `core.state_commands.READ_REQUESTS`
does not register - `state_graph_help`, `issues`, `ready_action_counts`, `help`,
`issue_work`, `list_drivers` - after the driver runtime's `state_read` description
told every driver "Use state_graph_help for action schemas" (that is the aitelier
MCP tool, not a transport action). The old refusal, "unknown or mutating query",
named neither the action nor the vocabulary, so the caller could not learn what
the door would accept.

This module pins the refusal against the REAL query door (a router built without
`api.main`), and reads the vocabulary from the registry itself, never a copy of
the text: a name the registry gains must show up in the refusal, and a name the
registry does not have must not be invented here.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.state_http import create_state_router
from core.db_manager import DBManager
from core.state_commands import READ_REQUESTS
from core.state_service import StateService
from tests.support import state_template

# The action the driver runtime used to be pointed at, and that the live backend
# was refused for. It is an MCP tool (mcp__aitelier__state_graph_help), not a
# READ_REQUESTS action - the two names being one word is the whole defect.
REFUSED_ACTION = "state_graph_help"
QUERY = "/api/state/query/"


@pytest.fixture
def service(tmp_path, state_db_copy):
    """Real State storage, built the way test_state_run_summary's fixture builds it."""
    return StateService(
        DBManager(state_db_copy(state_template.dbm_state, tmp_path / "host.sqlite")),
        actor="fixture", project_read_trusted=True)


@pytest.fixture
def door(service):
    """The real `/api/state` router, with no `api.main` app around it."""
    app = FastAPI()
    app.include_router(create_state_router(lambda: service, lambda: None))
    with TestClient(app) as client:
        yield client


def test_refusal_names_the_action_the_vocabulary_and_the_documenting_tool(door):
    response = door.post(QUERY + REFUSED_ACTION, json={})
    # (i) an unregistered action is still refused, with the status it always had.
    assert response.status_code == 422
    detail = response.json()["detail"]
    # (ii) the caller learns WHICH action was refused.
    assert REFUSED_ACTION in detail
    # (iii) and the whole registered read vocabulary, taken from the registry.
    missing = sorted(name for name in READ_REQUESTS if name not in detail)
    assert not missing, f"the refusal does not name registered read actions: {missing}"
    # (iv) and where their argument schemas are documented.
    assert "state_graph_help" in detail and "MCP tool" in detail


def test_a_registered_read_still_dispatches_on_the_same_door(door, service):
    """The positive arm: the 422 above is a refusal of the unknown, not of reads.

    The witness is a REGISTERED read (`list_projects`, imported from the registry
    rather than typed as an expectation) executed by the same app, so the refusal
    cannot pass by making every query fail.
    """
    assert "list_projects" in READ_REQUESTS
    service.create_project("game", "Game")
    response = door.post(QUERY + "list_projects", json={})
    assert response.status_code == 200, response.text
    assert [project["project_id"] for project in response.json()] == ["game"]
