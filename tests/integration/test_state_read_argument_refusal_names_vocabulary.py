"""Criterion `refusal-names-the-accepted-vocabulary`; issue iss-55b24e9f3bdb4d5a.

A read refused for a malformed ARGUMENT used to name only what the caller got
wrong ("Extra inputs are not permitted", "Field required") and never the
vocabulary that would have been accepted, so a caller who typed `status` for
`statuses` had to reconstruct the action's schema by hand. The refusal now
carries the accepted argument names for that action, derived from the request
MODEL at call time rather than typed anywhere.

These tests drive the REAL router (`api.state_http.create_state_router` over a
trusted service, exactly like `tests/integration/test_state_run_summary.py`), so
what is checked is the text the door actually produces, not a direct call to
`execute`.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.state_http import create_state_router
from core.state_commands import REQUESTS
from core.state_database import StateDatabase
from core.state_service import StateService


@pytest.fixture
def system(tmp_path):
    """A TRUSTED service (the driver's own credential level) over an opened project."""
    service = StateService(StateDatabase(str(tmp_path / "state.sqlite")), project_read_trusted=True)
    service.create_project("game", "Game")
    service.open_project("game")
    return service


def door(service):
    app = FastAPI()
    app.include_router(create_state_router(lambda: service, lambda: None))
    return TestClient(app)


def model_vocabulary(action):
    """The argument names that action accepts, and the required subset of them."""
    fields = REQUESTS[action].model_fields
    assert fields, f"{action} declares no argument fields to name"
    return fields, [name for name, field in fields.items() if field.is_required()]


def assert_names_vocabulary(detail, action):
    """The refusal names EVERY accepted argument of `action`, plus the required ones.

    Everything asserted here is derived from the request model, so a field added,
    renamed or dropped in `core/state_commands.py` moves this test with it.
    """
    fields, required = model_vocabulary(action)
    assert f"Accepted arguments for {action!r} ({len(fields)})" in detail, (
        f"the refusal does not announce {action}'s vocabulary: {detail!r}")
    for name in fields:
        assert name in detail, f"{action} accepts {name!r} but the refusal never names it: {detail!r}"
    required_at = detail.index("Required:")
    for name in required:
        assert name in required_at_text(detail), f"required argument {name!r} is not named as required: {detail!r}"
    if not required:
        assert "Required: none" in detail


def required_at_text(detail):
    return detail[detail.index("Required:"):]


def test_a_misnamed_argument_is_refused_with_the_accepted_vocabulary(system):
    """The measured case: `status` instead of `statuses` on list_issues."""
    with door(system) as c:
        response = c.post("/api/state/query/list_issues",
                          json={"project_id": "game", "status": ["open"]})
    assert response.status_code == 422
    detail = response.json()["detail"]
    # (ii) The field the caller actually got wrong is still named.
    assert "status" in detail
    assert "Extra inputs are not permitted" in detail
    # (iii) Every accepted name, and the required subset, derived from the model.
    assert_names_vocabulary(detail, "list_issues")
    assert "statuses" in detail, "the argument the caller should have used is never offered"
    assert "project_id" in detail, "vocabulary must name an argument the error text never mentions"


def test_a_missing_required_argument_is_refused_with_the_accepted_vocabulary(system):
    """The other measured shape: get_node {} -> `node_key` required, no vocabulary."""
    with door(system) as c:
        response = c.post("/api/state/query/get_node", json={})
    assert response.status_code == 422
    detail = response.json()["detail"]
    # (iv) The missing field, and the same derived vocabulary for THIS action.
    assert "node_key" in detail
    assert "Field required" in detail
    assert_names_vocabulary(detail, "get_node")


def test_the_door_still_dispatches_a_valid_read(system):
    """(v) Control: the vocabulary is added to the REFUSAL, not to every answer."""
    with door(system) as c:
        response = c.post("/api/state/query/list_issues",
                          json={"project_id": "game", "statuses": ["open"]})
    assert response.status_code == 200
    body = response.json()
    assert body["project_id"] == "game" and body["issues"] == []
    assert "Accepted arguments" not in response.text


def test_an_untrusted_caller_gets_todays_refusal_without_the_vocabulary(tmp_path):
    """A boundary, not an afterthought: the advice is for a TRUSTED caller only.

    `list_issues` is a PUBLIC read and the project here is opened, so an
    anonymous caller does reach argument validation through the real door - which
    is what makes this arm observable at all. What it must never reach is the
    structural text describing the project's request shape (see the comment above
    `anonymous` in core/state_commands.py), so the detail stays exactly what it
    was before iss-55b24e9f3bdb4d5a.
    """
    trusted = StateService(StateDatabase(str(tmp_path / "state.sqlite")), project_read_trusted=True)
    trusted.create_project("game", "Game")
    trusted.open_project("game")
    anonymous = StateService(StateDatabase(str(tmp_path / "state.sqlite")), project_read_trusted=False)
    with door(anonymous) as c:
        response = c.post("/api/state/query/list_issues",
                          json={"project_id": "game", "status": ["open"]})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "status" in detail and "Extra inputs are not permitted" in detail
    assert "Accepted arguments" not in detail
    assert "statuses" not in detail
