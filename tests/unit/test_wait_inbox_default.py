"""Owner 2026-11-29: wait_for_state_change carries the caller's private inbox by default, hands back
only UNREAD deliveries, and a caller with no inbox cursor yet gets the NEWEST unread page - before,
the flag was off unless named, read rows came back, and inbox_after=0 meant the oldest page (a
driver with 560 old letters saw October first and never the new verdict)."""
import asyncio
import pytest
from core.state_database import StateDatabase
from core.state_service import StateService
from core.state_commands import execute
from core.drivers import DriverRegistry
from tests.support import state_template


@pytest.fixture
def peers(tmp_path, state_db_copy):
    db = StateDatabase(state_db_copy(state_template.state_registry, tmp_path / "state.sqlite"))
    seed = StateService(db, actor="fixture", project_read_trusted=True)
    seed.create_project("beta", "beta")
    registry = DriverRegistry(db, "test-only-pepper-not-a-production-secret")
    for did in ["ada", "bob"]:
        registry.register(did, did, actor="test")
        registry.set_membership("beta", did, "member", 0, "fixture", actor="test")
    services = {did: StateService(db, actor="driver:" + did, driver_id=did, project_read_trusted=True) for did in ["ada", "bob"]}
    return db, services


def letters(s, n, start=0):
    return [s["ada"].driver_inbox.send_driver_message(f"k{start + i}", f"letter {start + i}", "body", target_driver_id="bob")
            for i in range(n)]


def wait(service, **kw):
    return asyncio.run(service.wait_for_state_change("beta", after=service.store.events("beta")[-1]["seq"], timeout_seconds=0, **kw))


def test_the_private_inbox_is_on_by_default_and_off_when_asked(peers):
    _, s = peers
    letters(s, 2)
    on = wait(s["bob"])
    assert [m["subject"] for m in on["driver_inbox"]] == ["letter 0", "letter 1"]
    assert on["next_inbox_after"] == 2
    off = wait(s["bob"], include_driver_inbox=False)
    assert "driver_inbox" not in off and "next_inbox_after" not in off


def test_a_caller_without_a_driver_identity_waits_unrefused_without_an_inbox(peers):
    db, _ = peers
    owner = StateService(db, actor="owner:test", project_read_trusted=True)
    result = asyncio.run(owner.wait_for_state_change("beta", after=0, timeout_seconds=0))
    assert "driver_inbox" not in result


def test_read_deliveries_are_never_handed_back(peers):
    _, s = peers
    sent = letters(s, 3)
    first = s["bob"].driver_inbox.list_driver_messages()["messages"][0]
    execute(s["bob"], "acknowledge_driver_message", {"delivery_id": first["delivery_id"], "expected_version": 1,
                                                     "request_key": "ack"}, allow_write=True)
    result = wait(s["bob"])
    assert [m["subject"] for m in result["driver_inbox"]] == ["letter 1", "letter 2"]
    assert all(m["status"] == "unread" for m in result["driver_inbox"])
    assert len(sent) == 3


def test_no_cursor_yet_means_the_newest_unread_page_oldest_first_and_the_cursor_at_the_head(peers):
    _, s = peers
    letters(s, 7)
    result = wait(s["bob"], limit=3)
    assert [m["subject"] for m in result["driver_inbox"]] == ["letter 4", "letter 5", "letter 6"]
    assert result["next_inbox_after"] == 7
    # Nothing new: the next wait from that cursor hands back nothing.
    again = wait(s["bob"], inbox_after=result["next_inbox_after"])
    assert again["driver_inbox"] == []


def test_a_cursor_reads_forward_page_by_page_and_moves_past_read_rows(peers):
    _, s = peers
    letters(s, 5)
    rows = s["bob"].driver_inbox.list_driver_messages()["messages"]
    execute(s["bob"], "acknowledge_driver_message", {"delivery_id": rows[2]["delivery_id"], "expected_version": 1,
                                                     "request_key": "ack3"}, allow_write=True)
    page = wait(s["bob"], inbox_after=1, limit=2)
    assert [m["subject"] for m in page["driver_inbox"]] == ["letter 1", "letter 3"]
    rest = wait(s["bob"], inbox_after=page["next_inbox_after"], limit=2)
    assert [m["subject"] for m in rest["driver_inbox"]] == ["letter 4"]
    assert rest["next_inbox_after"] == 5


@pytest.mark.asyncio
async def test_a_caller_that_did_not_ask_is_woken_by_a_new_letter_not_by_old_unread_ones(peers):
    _, s = peers
    letters(s, 2)
    after = s["bob"].store.events("beta")[-1]["seq"]
    # Old unread letters ride along but do not end the wait: it runs to its timeout.
    idle = await s["bob"].wait_for_state_change("beta", after=after, timeout_seconds=0.3)
    assert idle["timed_out"] is True and [m["subject"] for m in idle["driver_inbox"]] == ["letter 0", "letter 1"]
    # A letter that arrives during the wait ends it, and the answer holds the pending ones too.
    waiting = asyncio.create_task(s["bob"].wait_for_state_change("beta", after=after, timeout_seconds=10))
    # The boundary is the wait's first read of the inbox: give it time to make that read first
    # (under load 0.05 s was not always enough, and the letter then counted as already there).
    await asyncio.sleep(1.0)
    letters(s, 1, start=2)
    woke = await waiting
    assert woke["timed_out"] is False
    assert [m["subject"] for m in woke["driver_inbox"]] == ["letter 0", "letter 1", "letter 2"]
    # A caller that asked for the inbox (it keeps the cursor) is answered at once, as before.
    asked = await s["bob"].wait_for_state_change("beta", after=after, include_driver_inbox=True, timeout_seconds=5)
    assert asked["timed_out"] is False and len(asked["driver_inbox"]) == 3


def test_the_shared_public_reader_identity_never_gets_its_inbox_by_default(peers):
    db, s = peers
    DriverRegistry(db, "test-only-pepper-not-a-production-secret").seed(None)  # creates the active public row
    s["ada"].driver_inbox.send_driver_message("pub", "to the shared identity", "body", target_driver_id="public")
    public = StateService(db, actor="driver:public", driver_id="public", project_read_trusted=True)
    # It IS a readable recipient (so the default below is the exclusion, not a failed read)...
    asked = asyncio.run(public.wait_for_state_change("beta", after=0, include_driver_inbox=True, timeout_seconds=0))
    assert [m["subject"] for m in asked["driver_inbox"]] == ["to the shared identity"]
    # ...and the default leaves its inbox out.
    default = asyncio.run(public.wait_for_state_change("beta", after=0, timeout_seconds=0))
    assert "driver_inbox" not in default


def test_a_defaulted_inbox_that_cannot_be_read_never_fails_the_wait_but_an_asked_one_does(peers):
    db, _ = peers
    ghost = StateService(db, actor="driver:ghost", driver_id="ghost", project_read_trusted=True)
    result = asyncio.run(ghost.wait_for_state_change("beta", after=0, timeout_seconds=0))
    assert "driver_inbox" not in result
    with pytest.raises(Exception, match="not_inbox_recipient"):
        asyncio.run(ghost.wait_for_state_change("beta", after=0, include_driver_inbox=True, timeout_seconds=0))


def test_a_caller_that_did_not_ask_gets_a_short_page_and_the_count(peers):
    """Platform director 199: a bare wait carried the newest 100 unread, whole, at 216 KB on every
    return. The ride-along page is RIDE_ALONG long and says how many are unread in all."""
    from core.state_changes import RIDE_ALONG
    _, s = peers
    letters(s, 8)
    bare = wait(s["bob"])
    assert [m["subject"] for m in bare["driver_inbox"]] == [f"letter {n}" for n in range(8 - RIDE_ALONG, 8)]
    assert bare["driver_inbox_unread"] == 8
    # A caller that asked (or holds a cursor) gets its page as before, and no count.
    asked = wait(s["bob"], include_driver_inbox=True)
    assert len(asked["driver_inbox"]) == 8 and "driver_inbox_unread" not in asked
    forward = wait(s["bob"], inbox_after=2)
    assert len(forward["driver_inbox"]) == 6 and "driver_inbox_unread" not in forward
