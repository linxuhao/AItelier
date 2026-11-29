"""Owner 2026-11-29 (design owner-group-send r3): a file of the owner's library goes into a bound
group only after the owner confirmed it in the private chat - request_confirmation of send_media
with `group` (a host-tool record: HOST_CONN, never a connection), the owner's 「确认 <code>」,
run_confirmed's arming in this owner turn, then post_owner_group_media consumes exactly that call."""
from __future__ import annotations

import pytest

from core import state_channels, state_steward_confirmations as confirmations
from core.state_commands import STEWARD_WRITE_ACTIONS, execute
from core.state_graph import StateGraphError
from tests.unit.test_steward_connections import world  # noqa: F401
from tests.unit.test_steward_group_confirm import OWNER_WX, ROOM, group_turn, out_rows
from tests.unit.test_steward_media import group_ready_plain
from tests.unit.test_steward_oauth_confirm import relay

REF = "m_0123456789abcdef"
GROUP = "家庭群"


def owner_turn(world, turn="t-owner"):
    execute(world.steward, "set_steward_turn_audience", {"turn": turn, "audience": "owner"}, allow_write=True)


def owner_says(world, body, ref):
    return relay(world, body, ref, channel="wechat", sender=OWNER_WX)["message_id"]


def ask(world, requester, arguments=None, file_name="销户信.pdf"):
    return execute(world.steward, "create_steward_confirmation", {
        "name": "send_media", "arguments": arguments or {"ref": REF, "group": GROUP},
        "requester_message_id": requester, **({"file_name": file_name} if file_name else {})}, allow_write=True)


def arm(world, code, turn="t-owner"):
    return execute(world.steward, "get_steward_confirmation", {"code": code, "turn": turn}, allow_write=True)


def post(world, turn="t-owner", kind="file", group=GROUP, ref=REF, caption=None, key="og-1"):
    return execute(world.steward, "post_owner_group_media", {
        "request_key": key, "turn": turn, "kind": kind, "group": group, "ref": ref,
        **({"caption": caption} if caption is not None else {})}, allow_write=True)


def confirmed(world, monkeypatch, arguments=None, turn="t-owner"):
    group_ready_plain(world, monkeypatch)
    owner_turn(world, turn)
    asked = ask(world, owner_says(world, "把销户信发到家庭群", "o-1"), arguments)
    reply = relay(world, f"确认 {asked['code']}", "o-2", channel="wechat", sender=OWNER_WX)
    assert reply["confirmation"]["outcome"] == "confirmed"
    owner_turn(world, turn)  # the confirming reply starts the next owner turn
    return asked, reply


def test_the_whole_path_posts_once_and_names_the_owners_confirming_reply(world, monkeypatch):
    asked, reply = confirmed(world, monkeypatch)
    header = asked["text"].split("\n")[0]
    assert asked["code"] in header and "销户信.pdf" in header and GROUP in header, header
    got = arm(world, asked["code"])
    assert got["name"] == "send_media" and got["arguments"] == {"ref": REF, "group": GROUP} and got["status"] == "confirmed"
    posted = post(world)
    assert posted["posted"] and posted["group_ref"] == ROOM and posted["owner_authorized_by"] == reply["message_id"]
    assert out_rows(world, "media") == [("media", "[文件]", "og-1")]
    # Replayed by its key: the same answer; a second post of the same file needs a new confirmation.
    assert post(world)["message_id"] == posted["message_id"]
    assert post(world, key="og-2")["refused"] == "confirmation_required"
    # The dashboard's group record reads who authorized it.
    view = world.owner.groups.owner_view("wechat", ROOM)
    row = next(m for g in view["groups"] if g["group_ref"] == ROOM for m in g["messages"] if m["message_id"] == posted["message_id"])
    assert row["owner_authorized_by"] == reply["message_id"]


def test_no_arming_or_another_call_is_confirmation_required(world, monkeypatch):
    asked, _ = confirmed(world, monkeypatch)
    assert post(world)["refused"] == "confirmation_required", "run_confirmed did not arm it"
    arm(world, asked["code"])
    assert post(world, ref="m_ffffffffffffffff", key="og-3")["refused"] == "confirmation_required"
    assert post(world, caption="另一句", key="og-4")["refused"] == "confirmation_required"
    assert post(world, key="og-5")["posted"]


def test_only_the_recorded_owner_turn_posts(world, monkeypatch):
    asked, _ = confirmed(world, monkeypatch)
    arm(world, asked["code"])
    with pytest.raises(StateGraphError, match="owner_turn_only"):
        post(world, turn="not-the-recorded-turn")
    group_turn(world, senders=(OWNER_WX,), turn="gt9")
    with pytest.raises(StateGraphError, match="owner_turn_only"):
        post(world, turn="gt9")


def test_a_group_turn_cannot_ask_and_a_letter_is_no_requester(world, monkeypatch):
    group_ready_plain(world, monkeypatch)
    owner_turn(world)
    with pytest.raises(StateGraphError, match="not_outward"):
        execute(world.steward, "create_steward_confirmation", {"name": "send_media", "arguments": {"ref": REF, "group": GROUP},
                "requester_message_id": "x", "audience": "group"}, allow_write=True)
    with pytest.raises(StateGraphError, match="no_requester"):
        ask(world, "not-an-owner-message")
    with pytest.raises(StateGraphError, match="group_unbound"):
        ask(world, owner_says(world, "发到别的群", "o-9"), {"ref": REF, "group": "没有这个群"})
    with pytest.raises(StateGraphError, match="invalid_arguments"):
        ask(world, owner_says(world, "发", "o-10"), {"ref": "../etc/passwd", "group": GROUP})


def test_the_caption_is_exit_checked_but_private_content_is_what_the_owner_confirmed(world, monkeypatch):
    asked, _ = confirmed(world, monkeypatch, arguments={"ref": REF, "group": GROUP, "caption": "见 /home/example/x.pdf"})
    arm(world, asked["code"])
    posted = post(world, caption="见 /home/example/x.pdf")
    assert posted["posted"], "host_path is exempt on the owner-confirmed path"


def test_a_live_code_in_the_caption_is_still_refused_and_retired(world, monkeypatch):
    group_ready_plain(world, monkeypatch)
    live = world.owner.groups.issue_group_code("wechat", "另一个群")["code"]
    owner_turn(world)
    caption = f"码是 {live}"
    asked = ask(world, owner_says(world, "发", "o-1"), {"ref": REF, "group": GROUP, "caption": caption})
    relay(world, f"确认 {asked['code']}", "o-2", channel="wechat", sender=OWNER_WX)
    owner_turn(world)
    arm(world, asked["code"])
    with world.db.get_connection() as conn:
        retired_before = conn.execute("SELECT COUNT(*) FROM state_owner_channel_codes WHERE retired_at IS NOT NULL").fetchone()[0]
    held = post(world, caption=caption)
    assert held["refused"] == "withheld" and held["reason"]
    assert out_rows(world, "media") == []
    with world.db.get_connection() as conn:
        retired = conn.execute("SELECT COUNT(*) FROM state_owner_channel_codes WHERE retired_at IS NOT NULL").fetchone()[0]
    assert retired == retired_before + 1, "the live code the caption carried is retired"


def test_the_gateway_never_consumes_a_host_record():
    assert confirmations.HOST_CONN.startswith("_"), "no connection id can start with an underscore"
    from core.state_steward_connections import CONN_ID
    assert not CONN_ID.match(confirmations.HOST_CONN)
    assert "post_owner_group_media" in STEWARD_WRITE_ACTIONS


def test_the_confirmation_expires_after_ten_minutes(world, monkeypatch):
    asked, _ = confirmed(world, monkeypatch)
    arm(world, asked["code"])
    later = state_channels._now() + confirmations.TTL + confirmations.CLOCK_SKEW
    monkeypatch.setattr(confirmations, "_utcnow", lambda: later)
    assert post(world, key="og-late")["refused"] == "confirmation_required"


def test_the_owners_panel_marks_a_host_record(world, monkeypatch):
    asked, _ = confirmed(world, monkeypatch)
    rows = world.owner.steward_confirmations.list_recent()["confirmations"]
    row = next(r for r in rows if r["code"] == asked["code"])
    assert row["host_tool"] is True and row["raw_name"] == "send_media" and row["gw_name"] == "send_media"
