"""A private driver-inbox delivery id gets actionable guidance on the project path.

``acknowledge_director_message`` / ``resolve_director_message`` settle a
delivery in a PROJECT inbox. A caller who passes a delivery id from its own
PRIVATE driver inbox is refused ``unknown_delivery``, and the refusal's
``detail.message`` names the two private-inbox operations that do settle it
(``acknowledge_driver_message`` / ``resolve_driver_message(delivery_id,
expected_version, request_key)``, WITHOUT ``project_id``).

The hint is scoped to the caller's own private inbox: a delivery addressed to
another driver, or an id in no inbox, keeps the exact pre-change envelope
(``code=unknown_delivery``, ``detail.message="unknown_delivery"``) so the
project path leaks nothing about another driver's inbox. A refused call writes
no delivery or idempotency row.

The registered ``state_graph_write`` tool description advertises the private
driver-inbox operations and the no-``project_id`` rule, read through the real
``api.state_graph_tools.register_state_tools`` path.
"""
import pytest

from api import state_graph_tools
from core.drivers import DriverRegistry
from core.state_commands import execute
from core.state_database import StateDatabase
from core.state_service import StateService
from tests.support import state_template

PEPPER = "test-only-pepper-not-a-production-secret"
V2_SCHEMA = "aitelier.director-messaging.v2"
V3_SCHEMA = "aitelier.director-messaging.v3"
ACTIONS = ("acknowledge_director_message", "resolve_director_message")
DRIVER_INBOX_HINT_NAMES = ("acknowledge_driver_message", "resolve_driver_message")


@pytest.fixture
def world(tmp_path, state_db_copy):
    """Two projects, three drivers. ada is a member of alpha; bob and carol of beta."""
    db = StateDatabase(state_db_copy(state_template.state_registry, tmp_path / "state.sqlite"))
    seed = StateService(db, actor="fixture", project_read_trusted=True)
    seed.create_project("alpha", "alpha")
    seed.create_project("beta", "beta")
    registry = DriverRegistry(db, PEPPER)
    for driver_id in ["ada", "bob", "carol"]:
        registry.register(driver_id, driver_id, actor="test")
    registry.set_membership("alpha", "ada", "member", 0, "fixture", actor="test")
    registry.set_membership("beta", "bob", "member", 0, "fixture", actor="test")
    registry.set_membership("beta", "carol", "member", 0, "fixture", actor="test")
    services = {driver_id: StateService(db, actor="driver:" + driver_id, driver_id=driver_id,
                                        project_read_trusted=True)
                for driver_id in ["ada", "bob", "carol"]}
    return db, services


def _registered_descriptions():
    """Every description the real registration path hands to the tool decorator."""
    descriptions = {}

    def tool(name, kind, description):
        def decorate(fn):
            descriptions[name] = description
            return fn
        return decorate

    class MCP:
        def prompt(self, **kwargs):
            return lambda fn: fn

        def resource(self, *args, **kwargs):
            return lambda fn: fn

    state_graph_tools.register_state_tools(tool, MCP())
    return descriptions


def test_registered_write_description_names_driver_inbox_operations_and_no_project_id_rule():
    descriptions = _registered_descriptions()
    assert "state_graph_write" in descriptions, sorted(descriptions)
    description = descriptions["state_graph_write"]
    for name in ("send_driver_message", "acknowledge_driver_message",
                 "resolve_driver_message", "list_driver_messages"):
        assert name in description, name
    assert "resolve_driver_message(delivery_id, expected_version, request_key)" in description
    assert "WITHOUT project_id" in description
    assert "the message's project_id is context only" in description
    # The project-mailbox actions remain advertised beside the private ones.
    for name in ("send_director_message", "acknowledge_director_message",
                 "resolve_director_message"):
        assert name in description, name


def _private_delivery(services, target, *, sender="ada", project_id="alpha",
                      request_key="private-note"):
    """Send a private driver-inbox message and return its delivery id."""
    note = services[sender].driver_inbox.send_driver_message(
        request_key, "private subject", "private body",
        target_driver_id=target, project_id=project_id)
    return note["deliveries"][0]["delivery_id"]


def _snapshot(db, delivery_ids):
    """Row counts, the named driver-inbox deliveries' status/version, and the
    idempotency rows: a refused call must leave all of them unchanged."""
    with db.get_connection() as conn:
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("state_director_messages", "state_director_deliveries",
                          "state_director_idempotency", "driver_inbox_messages",
                          "driver_inbox_deliveries", "driver_inbox_requests")
        }
        deliveries = {
            delivery_id: tuple(conn.execute(
                "SELECT status, version FROM driver_inbox_deliveries WHERE delivery_id=?",
                (delivery_id,)).fetchone())
            for delivery_id in delivery_ids
        }
        idempotency = [tuple(row) for row in conn.execute(
            "SELECT actor, scope_project_id, operation, request_key "
            "FROM state_director_idempotency ORDER BY actor, operation, request_key")]
    return counts, deliveries, idempotency


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("protocol_version,schema", [("v2", V2_SCHEMA), ("v3", V3_SCHEMA)])
def test_own_private_delivery_refusal_hints_private_inbox_actions_without_mutating(
        world, action, protocol_version, schema):
    db, services = world
    own = _private_delivery(services, "bob", project_id="alpha", request_key="own-note")
    before = _snapshot(db, [own])

    result = execute(services["bob"], action, {
        "project_id": "beta", "delivery_id": own, "expected_version": 1,
        "request_key": f"{action}-{protocol_version}",
        "protocol_version": protocol_version}, allow_write=True)

    assert set(result) == {"schema", "code", "detail"}
    assert result["schema"] == schema
    assert result["code"] == "unknown_delivery"
    assert set(result["detail"]) == {"message"}
    message = result["detail"]["message"]
    for name in DRIVER_INBOX_HINT_NAMES:
        assert name in message, message
    assert "private driver inbox" in message
    assert "WITHOUT project_id" in message
    assert _snapshot(db, [own]) == before
    # The private delivery is still unread at version 1 and no idempotency row
    # recorded the refused request.
    counts, deliveries, _ = before
    assert deliveries[own] == ("unread", 1)
    assert counts["state_director_idempotency"] == 0


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("protocol_version,schema", [("v2", V2_SCHEMA), ("v3", V3_SCHEMA)])
def test_another_drivers_private_delivery_and_unknown_id_keep_exact_pre_change_envelope(
        world, action, protocol_version, schema):
    db, services = world
    foreign = _private_delivery(services, "carol", project_id="alpha",
                                request_key="carol-note")
    missing = "00000000-0000-4000-8000-000000000000"
    before = _snapshot(db, [foreign])

    for index, delivery_id in enumerate((foreign, missing)):
        result = execute(services["bob"], action, {
            "project_id": "beta", "delivery_id": delivery_id, "expected_version": 1,
            "request_key": f"{action}-{protocol_version}-{index}",
            "protocol_version": protocol_version}, allow_write=True)
        assert result == {
            "schema": schema,
            "code": "unknown_delivery",
            "detail": {"message": "unknown_delivery"},
        }
        assert "acknowledge_driver_message" not in result["detail"]["message"]
        assert "resolve_driver_message" not in result["detail"]["message"]
        # The two refusals are byte-identical: another driver's delivery is
        # indistinguishable from an id that exists nowhere.
        assert _snapshot(db, [foreign]) == before
    _, deliveries, _ = before
    assert deliveries[foreign] == ("unread", 1)


def test_own_private_delivery_hint_is_not_attached_for_the_sender_or_another_caller(world):
    """The hint follows the ADDRESSEE only: ada sent the note, carol received it,
    bob is neither. None of the non-addressees may learn it is in someone's inbox."""
    db, services = world
    own = _private_delivery(services, "carol", project_id="alpha", request_key="carol-only")
    before = _snapshot(db, [own])

    for caller in ("ada", "bob"):
        result = execute(services[caller], "acknowledge_director_message", {
            "project_id": "alpha" if caller == "ada" else "beta",
            "delivery_id": own, "expected_version": 1,
            "request_key": f"non-addressee-{caller}"}, allow_write=True)
        assert result == {
            "schema": V2_SCHEMA, "code": "unknown_delivery",
            "detail": {"message": "unknown_delivery"}}
    assert _snapshot(db, [own]) == before
