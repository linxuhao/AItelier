"""The steward in the owner's family group (step 23, design-steward 7.7): WeChat first, then
Slack private channels (7.7.19: the same rules, only the platform layer changes - here, a Slack
reply carries no WeChat quote line since Slack answers in the asker's thread, and a Slack group
has no media switch, its app receiving only mentions).

The owner binds up to GROUP_LIMITS["groups_per_channel"] groups per channel (step 23.1,
design-steward 7.7.24), each with a group code (`G-XXXX-XXXX`, 10 minutes, once, kind 'group'
in state_owner_channel_codes, issued with the group's name: required and unlike every bound
group's, on any channel) that the owner's bound account posts in the group; the steward's
HOST relays every @-message the bridge hands over
(`relay_group_message`) and posts the steward's last words back (`post_group_reply`).
What the backend decides here, in code, never the model nor the message text:

- who spoke: `sender_role` is `owner` only when the sender is the channel's CURRENT bound
  account (core.state_channels.require_bound's read), else `member`;
- the bounds (GROUP_LIMITS, owner's numbers of 2026-11-20 and the platform director's
  ruling of 2026-11-20 on Q6: code constants, never read from the environment, pinned by
  tests): 60 accepted questions per group and hour, 20 per member (`sender_ref`, so a
  dashboard rename never resets it; the owner counts toward the 60 only), 120 outbound
  group messages per account (channel) and hour (`group_quota_account`), one quota notice
  per group and hour, a message the channel dates more than 10 minutes ago is dropped,
  rows are kept 30 days;
- the exit check on a reply (live codes of either kind, any non-public project's id or
  title, a host path): the group gets the fixed sentence, the original is kept withheld
  for the owner;
- the turn audience the steward's host records each turn (`set_steward_turn_audience`):
  the family memory (`note_family_memory`, `list_family_memory`) is accepted only on a
  request with the public-read header that names the recorded turn (`turn`), whose
  recorded audience is a bound group;
- the group reminders (step 25 C11, design-steward 7.9.4): `post_group_notice` posts a
  reminder's text, the owner's exact words, taken from the schedule row (never from the
  call) after that row fired for that due time, to the group the row recorded if that binding
  still stands, through the same exit check, at most group_notices_per_hour per group (apart
  from the 60 questions) and within the account's 120 outbound messages an hour. No model
  turn: the host sends it like a reply;
- confirmations of outward actions asked for in the group (step 24, design-steward 7.8.9,
  core.state_steward_confirmations): the requester's exact reply (the @ prefix taken off by
  the bridge) is decided in relay_group_message BEFORE the quotas, and the group gets one
  line written here (`confirmation_line`); a confirmation's text and that line are outbound
  rows held to group_sends_per_hour per group (`group_send_budget`, apart from the 60
  questions) and to the account's 120.

None of these writes a State event and none notifies a subscriber: a group message must
never reach the steward as an owner-audience runtime event (7.7.7). Logs carry channel,
group, sender, time and length, never a body. Every table is private
(core.state_privacy.PRIVATE_STATE_TABLES).
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import unicodedata
from datetime import datetime, timedelta
from types import MappingProxyType
from uuid import uuid4

from core.message_body_guard import refuse_credential_body
from core import media_types, owner_text, state_channels
from core import state_steward_confirmations as confirmations
from core.state_channels import (BODY_MAX_BYTES, CHANNELS, CODE_TTL, _code_hash, _require_utf8, _written_at,
                                 digit_windows, require_bound)
from core.state_graph import StateConflict, StateGraphError, StateNotFound
from core.state_privacy import writer_only_read
from core.state_schema_migration import add_column_if_missing
from core.state_steward import _hash, steward_project

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS state_owner_groups (
 channel TEXT NOT NULL CHECK(channel IN ('slack','wechat')),
 group_ref TEXT NOT NULL CHECK(group_ref<>''),
 label TEXT, mention_prefix TEXT NOT NULL, bound_at TEXT NOT NULL, revoked_at TEXT,
 PRIMARY KEY(channel, group_ref));
CREATE TABLE IF NOT EXISTS state_group_messages (
 message_id TEXT PRIMARY KEY,
 channel TEXT NOT NULL, group_ref TEXT NOT NULL,
 direction TEXT NOT NULL CHECK(direction IN ('in','out')),
 kind TEXT NOT NULL,
 accepted INTEGER NOT NULL DEFAULT 0 CHECK(accepted IN (0,1)),
 sender_ref TEXT, sender_role TEXT CHECK(sender_role IS NULL OR sender_role IN ('owner','member')),
 channel_message_ref TEXT, body TEXT, original TEXT, withheld_reason TEXT,
 reply_to TEXT, answered_by TEXT, request_key TEXT, at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS state_group_messages_inbound
 ON state_group_messages(channel, group_ref, channel_message_ref) WHERE direction='in';
CREATE UNIQUE INDEX IF NOT EXISTS state_group_messages_reply_key
 ON state_group_messages(request_key) WHERE direction='out' AND request_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS state_group_messages_window ON state_group_messages(channel, direction, at);
CREATE TABLE IF NOT EXISTS state_group_members (
 channel TEXT NOT NULL, group_ref TEXT NOT NULL, sender_ref TEXT NOT NULL CHECK(sender_ref<>''),
 ordinal INTEGER NOT NULL, label TEXT, named_at TEXT,
 PRIMARY KEY(channel, group_ref, sender_ref));
CREATE TABLE IF NOT EXISTS state_family_memory (
 entry_id TEXT PRIMARY KEY, channel TEXT NOT NULL, group_ref TEXT NOT NULL, text TEXT NOT NULL,
 added_by_role TEXT, added_by_ref TEXT, at TEXT NOT NULL, deleted_at TEXT);
CREATE TABLE IF NOT EXISTS state_family_note (
 channel TEXT NOT NULL, group_ref TEXT NOT NULL, text TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(channel, group_ref));
CREATE TABLE IF NOT EXISTS state_steward_turn_audience (
 id INTEGER PRIMARY KEY CHECK(id=1), turn TEXT NOT NULL,
 audience TEXT NOT NULL CHECK(audience IN ('owner','group')),
 channel TEXT, group_ref TEXT, sender_refs_json TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS state_pending_groups (
 channel TEXT NOT NULL, room_ref TEXT NOT NULL CHECK(room_ref<>''), mention_prefix TEXT NOT NULL,
 code_hash TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(channel, room_ref));
CREATE TABLE IF NOT EXISTS state_group_media_purges (
 purge_id TEXT PRIMARY KEY, channel TEXT NOT NULL, group_ref TEXT NOT NULL, epoch TEXT NOT NULL,
 reason TEXT NOT NULL, backend_rows INTEGER NOT NULL, rows_before INTEGER NOT NULL, rows_after INTEGER NOT NULL,
 files_unlinked INTEGER NOT NULL, files_shared INTEGER NOT NULL, bytes_freed INTEGER NOT NULL, at TEXT NOT NULL);
"""

# The platform director's ruling of 2026-11-20 (design 7.7.10, Q6): the group bounds live in
# CODE, here, in the layer that enforces them; no environment variable overrides them (unlike
# core.state_channels.rate_limits) and tests pin every number. Reopen only when the owner asks
# to tune a limit without a code change. The plugin keeps its own (merge and tool-call bounds,
# integrations/dsh-director/lib/channels.mjs GROUP_LIMITS) and the bridge its send gap and
# backstop (integrations/wechat-bridge/bridge.mjs GROUP_SEND_LIMITS); no key is in two places.
GROUP_LIMITS = MappingProxyType({
    "group_per_hour": 60, "member_per_hour": 20, "account_out_per_hour": 120, "notice_per_hour": 1,
    "fresh_minutes": 10, "retention_days": 30,
    # One reply is one WeChat message (the bridge splits at 1500): quote line + body <= this.
    "reply_chars": 1400,
    # Step 25 C11 (design-steward 7.9.4): the owner's group reminders, counted apart from the 60
    # questions: a group gets at most 60 + 1 + 1 + 20 + 6 = 88 messages an hour, under the
    # bridge's 90 backstop; every one also counts toward account_out_per_hour.
    "group_notices_per_hour": 6,
    # Step 24 (design-steward 7.8.9): the 20 of that sum - confirmation texts, the lines
    # deciding them and (step 24.2, 7.8.12) send_media's files, apart from the 60 questions.
    "group_sends_per_hour": 20,
    # Step 23.1 (design-steward 7.7.24, owner 2026-11-22): a channel binds at most this many
    # groups (the bridge takes at most 10 rooms); each its own family memory, lists and reminders.
    "groups_per_channel": 3,
    # r44w (design-steward 7.7.7, director 583): the owner-conversation lines telling the owner
    # a group reply was withheld; further withholds that hour stay in the group record only.
    "withheld_owner_lines_per_hour": 3,
    # design/steward-group-media.md (owner 2026-11-23, 「一天， 标出谁发的，20件」): a mention
    # turn's `recent` lists at most this many of its group's kept media, each with its sender.
    "kept_recent_items": 20,
})
# A group's name (7.7.9): required, at most this many characters after NFKC, unlike every bound
# group's on any channel; a group bound before names were required is given DEFAULT_GROUP_LABEL.
GROUP_LABEL_CHARS = 20
# Step 24.2d (7.8.12c "九"): the most UTF-8 a make_document's text check carries (post_group_media).
TEXT_CHECK_BYTES = 262144
DEFAULT_GROUP_LABEL = "家庭群"
# The name a CHANNEL carried for a group member (the owner's ruling of 2026-11-23,
# 「让微信桥带上发送者昵称/微信id」: the group event's `sender_name`) becomes that member's
# label. Bounded like the owner's own naming of a member (name_group_member: 1-20 characters)
# and a group's name, so one name never makes a line of its own; member_name trims it, cuts a
# longer one to this, and a blank answer is no name at all.
MEMBER_NAME_CHARS = 20
# The outbound kinds group_sends_per_hour counts - the one list send_refusal reads, so every
# path that posts one of them is held to the same budget.
GROUP_SEND_KINDS = ("confirmation", "confirmation_line", "media", "media_notice")
# The family memory (7.7.8a, director 420): bounded, the same 30 days as the group rows.
FAMILY_LIMITS = MappingProxyType({"entries": 100, "entry_chars": 200, "note_chars": 1000, "show_chars": 20000})
# Step 0 item 1 (7.7.11) decides this: True only if the owner's id in a group is NOT the
# account's 1:1 id - then a valid group code posted by anyone records a pending group the
# owner picks on the dashboard (7.7.9 last item) instead of binding on the owner's post.
PICK_PENDING_GROUPS = False

# What the group sees instead of a withheld reply is core.owner_text group_withheld: the same
# words steward.md tells the model to use for "no such project" and "cannot say here", so the
# three read alike (7.7.7).
# What the owner is told when the exit check holds something back (a reminder or a list item,
# step 25): which kind of thing it found, never the thing itself.
WITHHELD_REASONS = MappingProxyType({"live_code": "a live binding code", "private_project":
                                     "the name or id of a project that is not public",
                                     "host_path": "a path on the host"})
# r44w (7.7.7 「业主那一侧也要知道」): the same kinds, as the owner's conversation reads them in
# the one line code writes there when a group reply is withheld - never the reply, never what
# it named: core.owner_text withheld_owner_line and withheld_<kind>, in the owner's language.
# WITHHELD_OWNER_SUBJECT is that message's subject (record data: core.state_owner_questions
# finds these messages by it).
WITHHELD_OWNER_SUBJECT = "群里没发出的回答"
# A member over their quota gets core.owner_text group_quota.
# The line a group gets when the requester's reply decided a confirmation (7.8.9 step 4):
# code's words, never the model's, in the owner's language (core.owner_text group_<outcome>).
# The only refusals here are about the message's time (a group message is never undated):
# fixed words, never the internal token (review F4).
CONFIRMATION_OUTCOMES = ("confirmed", "cancelled", "expired", "refused")


def confirmation_line(outcome: str, code: str) -> str:
    return owner_text.texts()["group_" + outcome].format(code=code)
# A group gets core.owner_text group_bind once it is bound.
# design/steward-group-media.md (owner 2026-11-23, R2): the lines a group reads when the owner
# turns its media switch on and off - code's words, posted by the host (group_media_notice), the
# switch is ON only once the first was sent, and the second goes out only after the purge's
# receipt is recorded, so 「已经删除」 is true when it is read: core.owner_text group_media_on and
# group_media_off, in the owner's language.
# The switch's states (section 1): only 'on' stores; the host owes the on-notice in on_pending
# and the purge receipt, then the off-notice, in off_notice.
MEDIA_KEEP_STATES = ("off", "on_pending", "on", "off_notice")
# A notice whose send failed this many times falls back to off (refusals decided before a send
# are not failures and are not counted).
MEDIA_NOTICE_ATTEMPTS = 3
OWNER_LABEL = "业主"
# 7.9.4 step 4 (director 489 (b)): a group reminder's row is kind 'notice' with sender_role NULL
# (step 23's CHECK stays owner/member). A reader that names a row's sender reads it as this.
STEWARD_NOTICE_LABEL = "管家通知"
_STEMS = "甲乙丙丁戊己庚辛壬癸"
# Crockford base32 (no I L O U).
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_GROUP_CODE = re.compile(r"G([%s]{8})" % _CROCKFORD)
# The exit check's host paths (7.7.7 item 3), a closed enumeration of the forms the steward's
# context and this host carry: the home forms (`~/` covers ~/.AItelier and ~/.aitelier-secrets),
# the container's /app/ and the system roots. Matched as substrings of the NFKC-folded body,
# so a full-width ／ or ～ is the same path. A web address is not a host path: http(s) URLs are
# taken out before the match, so 'https://apps.apple.com/cn/app/…' or a site's '/home/' page
# passes (a host path dressed as a URL's path is a rewording, like any paraphrase, 7.7.2).
# Ordinary text with slashes ('A/B 测试', 'and/or', '3/4') names none of them and passes.
_PATHS = ("~/", "/home/", "/root/", "/app/", "/tmp/", "/srv/", "/opt/", "/var/", "/etc/", "/run/")
# The URL's characters are a narrow set (no '~', ',', ';', quotes or brackets), so a URL never
# swallows a path written right after it ('https://x.cn，~/.AItelier' is still withheld).
_WEB_URL = re.compile(r"https?://[a-z0-9\-._:/?#@%&=+]*")
# The platform's own name (also the private project `aitelier`'s id) and the steward's own
# project are the exit check's only exemptions (7.7.7 item 2).
_EXEMPT_TERMS = frozenset({"aitelier", "aitelier-home"})


def member_label(ordinal: int) -> str:
    return "成员" + (_STEMS[ordinal - 1] if 1 <= ordinal <= len(_STEMS) else str(ordinal))


def member_name(carried) -> str | None:
    """The name a channel carried for a group member (its group event's `sender_name`), or
    None when it carried none: NFKC, whitespace (a newline in a nickname included) collapsed to
    one space, trimmed, cut to MEMBER_NAME_CHARS characters. Anything that is not text, and
    anything left blank, is None - a placeholder is not a name - so the member keeps the 成员X
    alias `member_label` gives, exactly as before this field existed. Only the first 200
    characters of a carried name are read, so an absurd one costs nothing."""
    if not isinstance(carried, str):
        return None
    name = " ".join(unicodedata.normalize("NFKC", carried[:200]).split())
    return name[:MEMBER_NAME_CHARS].strip() or None


def normalise_group_code(text) -> str:
    """NFKC, upper case, without whitespace and '-': 'g-7k2m q9xd' -> 'G7K2MQ9XD'."""
    folded = unicodedata.normalize("NFKC", str(text)).upper()
    return "".join(ch for ch in folded if not ch.isspace() and ch != "-")


def group_code_hash(pepper: str, channel: str, code: str) -> str:
    """A group code's stored digest: the account codes' keyed HMAC with the kind in the
    message (`owner-channel-code:group:{channel}:{code}`), so a group code and an account
    code can never stand for each other. The account form stays as it is (no live account
    code is invalidated by this change); 'group' is never a channel name."""
    return _code_hash(pepper, f"group:{channel}", code)


def _cjk(text: str) -> bool:
    return any(unicodedata.east_asian_width(ch) in ("W", "F") for ch in text)


def _ascii_word(term: str, folded: str) -> bool:
    return re.search(r"(?<![a-z0-9_\-])" + re.escape(term) + r"(?![a-z0-9_\-])", folded) is not None


def private_terms(conn):
    """Every non-public project's id and title (the exit check's names), minus the two
    exemptions."""
    rows = conn.execute(
        "SELECT p.project_id, p.title FROM state_projects p LEFT JOIN state_project_access a "
        "ON a.project_id=p.project_id AND a.visibility='public' WHERE a.project_id IS NULL").fetchall()
    terms = set()
    for project_id, title in rows:
        if project_id == "aitelier-home":
            continue
        for term in (project_id, title):
            if isinstance(term, str):
                folded = unicodedata.normalize("NFKC", term).casefold().strip()
                if folded and folded not in _EXEMPT_TERMS:
                    terms.add(folded)
    return terms


def _now():
    """The channels' clock (core.state_channels._now, which tests replace)."""
    return state_channels._now()


def kept_cutoff(moment):
    """The oldest time a kept medium's row is still alive (design/steward-group-media.md section
    4): limits.kept_hours of the one media-types table, which the host's library reads too."""
    return (moment - timedelta(hours=media_types.limits()["kept_hours"])).isoformat()


def _initialize_schema(db) -> None:
    """The schema setup, run once per process per database file (core.state_schema_setup)."""
    with db.get_connection() as conn:
        conn.executescript(SCHEMA)
        # Step 24.2 (7.8.12): a group message's attachments as metadata (core.media_types).
        add_column_if_missing(conn, "state_group_messages", "attachments_json", "TEXT")
        # Step 23.1 (7.7.24): a channel binds several groups. The live database of step 23
        # carries the one-live-group-per-channel index (CREATE ... IF NOT EXISTS never
        # removes it), and its bound group may have no name; a question row records the
        # turn that took it (post_group_reply answers it only in that turn, 7.7.7).
        conn.execute("DROP INDEX IF EXISTS state_owner_groups_one_live")
        add_column_if_missing(conn, "state_group_messages", "turn", "TEXT")
        # r44w (7.7.7): a withheld reply's row names the owner-conversation line it caused.
        add_column_if_missing(conn, "state_group_messages", "owner_notice", "TEXT")
        # Owner 2026-11-29 (design owner-group-send r3): a file the owner confirmed in the private
        # chat into this group names the owner's confirming reply (its message id).
        add_column_if_missing(conn, "state_group_messages", "owner_authorized_by", "TEXT")
        # design/steward-group-media.md section 1 (owner 2026-11-23): the group's media switch,
        # default off; the epoch (media_keep_at) notices and purges name; the failed sends of
        # this epoch; why it waits or fell back; the purge this switch still owes a receipt for
        # (its reason and the backend rows the transition deleted) and the epoch last purged.
        add_column_if_missing(conn, "state_owner_groups", "media_keep",
                              "TEXT NOT NULL DEFAULT 'off' CHECK(media_keep IN ('off','on_pending','on','off_notice'))")
        add_column_if_missing(conn, "state_owner_groups", "media_keep_at", "TEXT")
        add_column_if_missing(conn, "state_owner_groups", "media_keep_attempts", "INTEGER NOT NULL DEFAULT 0")
        add_column_if_missing(conn, "state_owner_groups", "media_keep_note", "TEXT")
        add_column_if_missing(conn, "state_owner_groups", "media_purged_at", "TEXT")
        add_column_if_missing(conn, "state_owner_groups", "media_purge_reason", "TEXT")
        add_column_if_missing(conn, "state_owner_groups", "media_purge_rows", "INTEGER NOT NULL DEFAULT 0")
        # A group bound to a paused channel (the bridge's structured status snapshot): the short
        # reason code and when it was suspended, or NULL while the group is running.
        add_column_if_missing(conn, "state_owner_groups", "paused_reason", "TEXT")
        add_column_if_missing(conn, "state_owner_groups", "paused_at", "TEXT")
        for (channel, group_ref) in conn.execute(
                "SELECT channel,group_ref FROM state_owner_groups WHERE revoked_at IS NULL AND "
                "(label IS NULL OR trim(label)='') ORDER BY bound_at").fetchall():
            conn.execute("UPDATE state_owner_groups SET label=? WHERE channel=? AND group_ref=?",
                         (StateGroups._free_label(conn), channel, group_ref))
        # Director 602 defect 6: a live group's name is unique in the database too. A name two
        # live groups share (none should: the code refuses it) is renamed on the later one
        # first, so the index can be made.
        seen = set()
        for (channel, group_ref, label) in conn.execute(
                "SELECT channel,group_ref,label FROM state_owner_groups WHERE revoked_at IS NULL "
                "ORDER BY bound_at").fetchall():
            if label in seen:
                label = StateGroups._free_label(conn)
                conn.execute("UPDATE state_owner_groups SET label=? WHERE channel=? AND group_ref=?",
                             (label, channel, group_ref))
            seen.add(label)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS state_owner_groups_live_label ON "
                     "state_owner_groups(label) WHERE revoked_at IS NULL")
        conn.commit()


class StateGroups:
    def __init__(self, store, actor, driver_id=None, steward=None, channels=None, public_view=False):
        self.store, self.actor, self.driver_id = store, actor, driver_id
        self.steward, self.channels = steward, channels
        self.project_read_trusted = store.project_read_trusted
        self.public_view = public_view
        from core.state_privacy import UntrustedDatabase
        if not isinstance(store.db, UntrustedDatabase):
            # Once per process per database file (core.state_schema_setup).
            from core.state_schema_setup import once
            once(store.db, "groups", _initialize_schema, store.db)

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _log(event, channel, group_ref, sender_ref, size=None):
        log.warning("owner group %s channel=%s group_ref=%s sender_ref=%s at=%s%s", event, channel, group_ref,
                    sender_ref, _now().isoformat(), "" if size is None else f" bytes={size}")

    @staticmethod
    def _live_group(conn, channel, group_ref):
        """The live binding of exactly this group (a channel may have several, 7.7.24)."""
        return conn.execute("SELECT * FROM state_owner_groups WHERE channel=? AND group_ref=? AND revoked_at IS NULL",
                            (channel, group_ref)).fetchone()

    @staticmethod
    def _live_count(conn, channel):
        return conn.execute("SELECT COUNT(*) FROM state_owner_groups WHERE channel=? AND revoked_at IS NULL",
                            (channel,)).fetchone()[0]

    @staticmethod
    def _label_taken(conn, label):
        """Whether a bound group of ANY channel has this name (NFKC): the owner's turn, a group
        wake and the dashboard tell groups apart by name alone (7.7.9, review F3)."""
        return any(unicodedata.normalize("NFKC", r[0]).strip() == label for r in conn.execute(
            "SELECT label FROM state_owner_groups WHERE revoked_at IS NULL AND label IS NOT NULL"))

    @staticmethod
    def _code_labels(conn, channel, moment):
        """The names (NFKC, trimmed) that the live unused group codes of every channel but
        `channel` hold (every channel's, for None): such a code binds later under its name
        (review F4)."""
        return {unicodedata.normalize("NFKC", r[0]).strip() for r in conn.execute(
            "SELECT label FROM state_owner_channel_codes WHERE kind='group' AND channel IS NOT ? AND used_at IS NULL "
            "AND retired_at IS NULL AND expires_at>? AND label IS NOT NULL", (channel, moment.isoformat()))}

    @classmethod
    def _free_label(cls, conn, channel=None):
        """DEFAULT_GROUP_LABEL, or with a number when a bound group already has it or a live
        unused group code of another channel than `channel` holds it (director 602 defect 6: the
        F4 hole for a code issued before names were required)."""
        held = cls._code_labels(conn, channel, _now())
        label, n = DEFAULT_GROUP_LABEL, 1
        while cls._label_taken(conn, label) or label in held:
            n += 1
            label = f"{DEFAULT_GROUP_LABEL}{n}"
        return label

    @staticmethod
    def group_label(label) -> str:
        """A group's name as given on the dashboard: NFKC, trimmed, 1-GROUP_LABEL_CHARS characters."""
        label = unicodedata.normalize("NFKC", "" if label is None else str(label)).strip()
        if not label or len(label) > GROUP_LABEL_CHARS:
            raise StateGraphError(f"invalid_label: a group's name is 1-{GROUP_LABEL_CHARS} characters")
        return label

    def _room_refusal(self, conn, channel, group_ref, label):
        """Why this group cannot be bound now, or None (7.7.9 step 5): it is bound already
        (group_already_bound, only the same room), the channel is full (too_many_groups), or a
        bound group of any channel has its name (group_label_taken)."""
        if self._live_group(conn, channel, group_ref) is not None:
            return "group_already_bound"
        if self._live_count(conn, channel) >= GROUP_LIMITS["groups_per_channel"]:
            return "too_many_groups"
        if label and self._label_taken(conn, unicodedata.normalize("NFKC", label).strip()):
            return "group_label_taken"
        return None

    @staticmethod
    def _member(conn, channel, group_ref, sender_ref, role, name=None):
        """The sender's stable name in this group: 业主, the owner's dashboard label, or
        成员甲.. by first appearance (the row is made on first sight).

        `name` (the owner's ruling of 2026-11-23, 「让微信桥带上发送者昵称/微信id」) is the name
        the channel carried for this sender (already through `member_name`): a member row
        without a label takes it, and a row the BRIDGE named keeps up with it (a member who
        renames themselves on WeChat reads by the new name next time they speak). A label the
        OWNER gave (named_at set, `name_group_member`) is never overwritten by one - the
        dashboard's naming stays the owner's. No name: the row is made and read exactly as
        before, so an unnamed member keeps the 成员X alias byte for byte."""
        if role == "owner":
            return OWNER_LABEL
        row = conn.execute("SELECT ordinal,label,named_at FROM state_group_members WHERE channel=? AND group_ref=? "
                           "AND sender_ref=?", (channel, group_ref, sender_ref)).fetchone()
        if row is None:
            ordinal = conn.execute("SELECT COALESCE(MAX(ordinal),0)+1 FROM state_group_members WHERE channel=? "
                                   "AND group_ref=?", (channel, group_ref)).fetchone()[0]
            conn.execute("INSERT INTO state_group_members(channel,group_ref,sender_ref,ordinal,label) "
                         "VALUES(?,?,?,?,?)", (channel, group_ref, sender_ref, ordinal, name))
            return name or member_label(ordinal)
        if name and row["named_at"] is None and row["label"] != name:
            conn.execute("UPDATE state_group_members SET label=? WHERE channel=? AND group_ref=? AND sender_ref=?",
                         (name, channel, group_ref, sender_ref))
            return name
        return row["label"] or member_label(row["ordinal"])

    @staticmethod
    def _label_of(conn, channel, group_ref, sender_ref, role):
        if role == "owner":
            return OWNER_LABEL
        if role != "member":  # NULL: no person (the steward's rows); never read as a member
            return None
        row = conn.execute("SELECT ordinal,label FROM state_group_members WHERE channel=? AND group_ref=? "
                           "AND sender_ref=?", (channel, group_ref, sender_ref)).fetchone()
        return (row["label"] or member_label(row["ordinal"])) if row else None

    @staticmethod
    def _retain(conn, moment):
        cutoff = (moment - timedelta(days=GROUP_LIMITS["retention_days"])).isoformat()
        conn.execute("DELETE FROM state_group_messages WHERE at<?", (cutoff,))
        conn.execute("DELETE FROM state_family_memory WHERE at<?", (cutoff,))
        # A kept medium's row lives one day (design/steward-group-media.md section 4); the purge
        # ledger 30 days, like the rows it speaks for.
        conn.execute("DELETE FROM state_group_messages WHERE kind='kept_media' AND at<=?", (kept_cutoff(moment),))
        conn.execute("DELETE FROM state_group_media_purges WHERE at<?", (cutoff,))

    @staticmethod
    def _drop_kept(conn, channel, group_ref):
        """This group's kept media rows, deleted; how many."""
        return conn.execute("DELETE FROM state_group_messages WHERE channel=? AND group_ref=? AND kind='kept_media'",
                            (channel, group_ref)).rowcount

    @staticmethod
    def _media_keep_set(conn, channel, group_ref, state, moment, purge=None, purge_rows=0):
        """One transition of the group's media switch (design/steward-group-media.md section 1):
        the new state and a new epoch, the attempts and the note cleared. `purge` (off, unbind,
        rebind) makes a purge owed: the host purges the library's kept copies and records the
        receipt (record_group_media_purge) under the epoch set here; the backend rows the
        transition deleted are added to what that receipt will say."""
        extra, args = "", []
        if purge:
            extra = (", media_purge_rows=CASE WHEN media_purge_reason IS NULL THEN ? ELSE media_purge_rows+? END,"
                     " media_purge_reason=?")
            args = [purge_rows, purge_rows, purge]
        conn.execute("UPDATE state_owner_groups SET media_keep=?, media_keep_at=?, media_keep_attempts=0, "
                     f"media_keep_note=NULL{extra} WHERE channel=? AND group_ref=?",
                     (state, moment.isoformat(), *args, channel, group_ref))

    def _media_keep_reset(self, conn, channel, group_ref, moment, reason):
        """Unbind and rebind (R2): the switch goes back to off with a new epoch and owes a purge,
        when it was ever used (a group whose switch was never touched has nothing to purge)."""
        row = conn.execute("SELECT media_keep_at FROM state_owner_groups WHERE channel=? AND group_ref=?",
                           (channel, group_ref)).fetchone()
        if row is not None and row["media_keep_at"] is not None:
            self._media_keep_set(conn, channel, group_ref, "off", moment, purge=reason,
                                 purge_rows=self._drop_kept(conn, channel, group_ref))

    @staticmethod
    def _count(conn, sql, args):
        return conn.execute(sql, args).fetchone()[0]

    def _out_row(self, conn, channel, group_ref, kind, body, moment, *, reply_to=None, original=None,
                 reason=None, request_key=None):
        """Every message sent into a group is first one stored outbound row: what the
        account's hourly outbound cap counts (7.7.8, 7.7.10)."""
        message_id = "gmsg-" + secrets.token_hex(10)
        conn.execute("INSERT INTO state_group_messages(message_id,channel,group_ref,direction,kind,accepted,body,"
                     "original,withheld_reason,reply_to,request_key,at) VALUES(?,?,?,'out',?,1,?,?,?,?,?,?)",
                     (message_id, channel, group_ref, kind, body, original, reason, reply_to, request_key,
                      moment.isoformat()))
        return message_id

    def _pepper(self):
        return self.channels._code_key()

    def send_refusal(self, conn, channel, group_ref, moment):
        """Whether one more confirmation text or deciding line may go into this group now:
        group_send_budget (group_sends_per_hour of GROUP_SEND_KINDS this hour), or
        group_quota_account (the account's outbound cap), or None."""
        hour = (moment - timedelta(hours=1)).isoformat()
        kinds = ",".join("?" * len(GROUP_SEND_KINDS))
        if self._count(conn, f"SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND group_ref=? AND "
                       f"direction='out' AND kind IN ({kinds}) AND at>?",
                       (channel, group_ref, *GROUP_SEND_KINDS, hour)) >= GROUP_LIMITS["group_sends_per_hour"]:
            return "group_send_budget"
        if self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND direction='out' AND at>?",
                       (channel, hour)) >= GROUP_LIMITS["account_out_per_hour"]:
            return "group_quota_account"
        return None

    def _live_group_codes(self, conn, moment):
        return {row["code_hash"]: row["channel"] for row in conn.execute(
            "SELECT code_hash,channel,expires_at FROM state_owner_channel_codes WHERE kind='group' "
            "AND used_at IS NULL AND retired_at IS NULL") if datetime.fromisoformat(row["expires_at"]) > moment}

    # ---------------------------------------------------------------- the owner (dashboard)
    def issue_group_code(self, channel, label):
        """A fresh group code for `channel` (owner session only), named `label` - the name of
        the group it binds (7.7.9, step 23.1): the channel must have a bound account and fewer
        than groups_per_channel bound groups (else too_many_groups), and no bound group of any
        channel nor a live unused group code of another channel may have that name (else
        group_label_taken). Any earlier unused group code of
        the channel stops working; account codes are untouched."""
        self.steward._owner()
        if channel not in CHANNELS:
            raise StateGraphError("invalid_channel")
        label = self.group_label(label)
        pepper = self._pepper()
        moment = _now()
        with self.store.transaction(write=True) as conn:
            account = conn.execute("SELECT sender_ref FROM state_owner_channels WHERE channel=? AND revoked_at IS NULL",
                                   (channel,)).fetchone()
            if account is None or account[0] is None:
                raise StateGraphError("channel_not_bound: bind your own account on this channel first")
            if self._live_count(conn, channel) >= GROUP_LIMITS["groups_per_channel"]:
                raise StateConflict(f"too_many_groups: at most {GROUP_LIMITS['groups_per_channel']} groups on a "
                                    "channel; unbind one first")
            if self._label_taken(conn, label):
                raise StateConflict("group_label_taken: a bound group already has this name; choose another")
            # Review F4: a live code of another channel with this name would bind second and be
            # refused in the group, where the dashboard never hears it - refuse it here instead.
            if label in self._code_labels(conn, channel, moment):
                raise StateConflict("group_label_taken: an unused code for another channel's group has this name; "
                                    "choose another")
            conn.execute("DELETE FROM state_owner_channel_codes WHERE channel=? AND kind='group' AND used_at IS NULL",
                         (channel,))
            code = "G" + "".join(secrets.choice(_CROCKFORD) for _ in range(8))
            conn.execute("INSERT INTO state_owner_channel_codes(code_hash,channel,issued_at,expires_at,kind,label) "
                         "VALUES(?,?,?,?,'group',?)",
                         (group_code_hash(pepper, channel, code), channel, moment.isoformat(),
                          (moment + CODE_TTL).isoformat(), label))
        return {"code": f"G-{code[1:5]}-{code[5:]}", "expires_at": (moment + CODE_TTL).isoformat()}

    def unbind_owner_group(self, channel, group_ref):
        """Unbind this one group (7.7.24) and delete everything kept about it; its family lists
        stay, shown on the dashboard only, without who of this group added or checked an item
        (7.9.5); the channel's other groups are untouched."""
        self.steward._owner()
        with self.store.transaction(write=True) as conn:
            row = self._live_group(conn, channel, group_ref)
            if row is not None:
                group = row["group_ref"]
                conn.execute("UPDATE state_owner_groups SET revoked_at=?, paused_reason=NULL, paused_at=NULL "
                             "WHERE channel=? AND group_ref=?", (_now().isoformat(), channel, group))
                # design/steward-group-media.md (R2): the media switch is off, and what it kept is
                # purged by the host under a new epoch (the revoked row keeps it).
                self._media_keep_reset(conn, channel, group, _now(), "unbind")
                # 7.9.5 (director 489 (a), step 23.1): this group's lists stay; who of this group
                # added or checked one of ITS items is forgotten (its members, and the owner's
                # account here) - an item of another group keeps its names.
                from core.state_lists import forget_group_senders
                forget_group_senders(conn, channel, group, [r[0] for r in conn.execute(
                    "SELECT sender_ref FROM state_group_members WHERE channel=? AND group_ref=? UNION "
                    "SELECT sender_ref FROM state_owner_channels WHERE channel=?", (channel, group, channel))])
                for table in ("state_group_messages", "state_group_members", "state_family_memory",
                              "state_family_note"):
                    conn.execute(f"DELETE FROM {table} WHERE channel=? AND group_ref=?", (channel, group))
                # Step 25 C11 (7.9.4): the reminders made for this binding stop; a new binding
                # (even of the same group: a new bound_at) never revives them.
                stopped = [r[0] for r in conn.execute(
                    "SELECT schedule_id FROM state_steward_schedules WHERE target='family_group' AND target_channel=? "
                    "AND target_group_ref=? AND target_bound_at=? AND deleted_at IS NULL AND enabled=1",
                    (channel, group, row["bound_at"]))]
                for schedule_id in stopped:
                    conn.execute("UPDATE state_steward_schedules SET version=version+1,enabled=0,next_run_at=NULL,"
                                 "updated_by='owner',updated_at=? WHERE schedule_id=?", (_now().isoformat(), schedule_id))
                    self.steward._schedule_changed(conn, schedule_id)
                disabled = len(stopped)
        if row is not None and disabled:
            self.steward._notify()
        return {"unbound": row is not None, "channel": channel, "group_ref": group_ref,
                **({"reminders_disabled": disabled} if row is not None else {})}

    def clear_group_messages(self, channel, group_ref):
        """The owner's 清空记录: every record row of this group goes. While its media switch is
        on, the kept media rows go with them, so the library's kept copies are owed a purge
        (reason 'clear', design/steward-group-media.md section 6): the host's sweep deletes them
        and records the receipt; the switch stays on and keeps its epoch. Off, any copy is
        already under the purge its turn-off owed."""
        self.steward._owner()
        with self.store.transaction(write=True) as conn:
            row = self._live_group(conn, channel, group_ref)
            if row is None:
                raise StateNotFound("group_not_bound")
            on = row["media_keep"] == "on"
            kept = self._drop_kept(conn, channel, row["group_ref"]) if on else 0
            deleted = kept + conn.execute("DELETE FROM state_group_messages WHERE channel=? AND group_ref=?",
                                          (channel, row["group_ref"])).rowcount
            if on:
                conn.execute("UPDATE state_owner_groups SET media_purge_rows=CASE WHEN media_purge_reason IS NULL "
                             "THEN ? ELSE media_purge_rows+? END, media_purge_reason=COALESCE(media_purge_reason,'clear') "
                             "WHERE channel=? AND group_ref=?", (kept, kept, channel, row["group_ref"]))
        return {"cleared": deleted}

    def set_group_media_keep(self, channel, group_ref, on):
        """The owner's media switch for this group (design/steward-group-media.md, owner
        2026-11-23 R2, section 1): whether the files people post here WITHOUT mentioning the
        steward are kept, one day, for a later mention in this group to read. Turning it on asks
        the host for the on-notice (on_pending) and nothing is stored until that line was sent
        (group_media_notice). Turning it off stops storing at once and deletes this group's kept
        rows here, in this transaction; the host purges the library's copies, the receipt is
        recorded, and only then is the off-notice posted. A click that changes nothing keeps the
        epoch. Answers {state, backend_rows_deleted?}. A Slack group has no switch (7.7.19): its app
        is sent only mentions, so there is never an un-mentioned file to keep (channel_no_kept_media)."""
        self.steward._owner()
        if not isinstance(on, bool):
            raise StateGraphError("invalid_request: on is true or false")
        if channel == "slack":
            raise StateGraphError("channel_no_kept_media: Slack sends the steward only the messages that mention it")
        moment = _now()
        deleted = None
        with self.store.transaction(write=True) as conn:
            row = self._live_group(conn, channel, group_ref)
            if row is None:
                raise StateNotFound("group_not_bound")
            state = row["media_keep"]
            if on and state in ("off", "off_notice"):
                # An off-notice still owed is dropped: the next line the group reads is the
                # on-notice, which is then true. A purge still owed stays owed (the check refuses
                # the on-notice until its receipt is recorded).
                state = "on_pending"
                self._media_keep_set(conn, channel, group_ref, state, moment)
            elif not on and state == "on":
                deleted = self._drop_kept(conn, channel, group_ref)
                state = "off_notice"
                self._media_keep_set(conn, channel, group_ref, state, moment, purge="off", purge_rows=deleted)
            elif not on and state == "on_pending":
                state = "off"  # nothing was announced and nothing was stored
                self._media_keep_set(conn, channel, group_ref, state, moment)
        self._log(f"media keep {'on' if on else 'off'} -> {state}", channel, group_ref, None)
        return {"state": state, **({"backend_rows_deleted": deleted} if deleted is not None else {})}

    def name_group_member(self, channel, group_ref, sender_ref, label):
        """The owner names a member the bridge reported in this group (7.7.4): only the label
        changes, so the quota window and the family memory keep their key (`sender_ref`). A
        name is per group (owner 2026-11-22, 7.7.21 item 8.6)."""
        self.steward._owner()
        label = unicodedata.normalize("NFKC", str(label)).strip()
        if not label or len(label) > 20:
            raise StateGraphError("invalid_label: 1-20 characters")
        with self.store.transaction(write=True) as conn:
            row = self._live_group(conn, channel, group_ref)
            if row is None:
                raise StateNotFound("group_not_bound")
            changed = conn.execute("UPDATE state_group_members SET label=?, named_at=? WHERE channel=? AND group_ref=? "
                                   "AND sender_ref=?", (label, _now().isoformat(), channel, row["group_ref"],
                                                       sender_ref)).rowcount
            if not changed:
                raise StateNotFound("unknown_member: this group never saw that sender")
        return {"named": True, "sender_ref": sender_ref, "label": label}

    def list_pending_groups(self):
        self.steward._owner()
        cutoff = (_now() - CODE_TTL).isoformat()
        with self.store.transaction() as conn:
            rows = conn.execute("SELECT channel,room_ref,mention_prefix,at FROM state_pending_groups WHERE at>? "
                                "ORDER BY at", (cutoff,)).fetchall()
        return {"pending": [{"channel": r["channel"], "room_ref_tail": r["room_ref"][-6:], "room_ref": r["room_ref"],
                             "mention_prefix": r["mention_prefix"], "at": r["at"]} for r in rows]}

    def pick_pending_group(self, channel, room_ref):
        """The owner binds a group the bridge reported with a valid group code in the last 10
        minutes (only on the PICK_PENDING_GROUPS path). Never chooses between two."""
        self.steward._owner()
        moment = _now()
        cutoff = (moment - CODE_TTL).isoformat()
        with self.store.transaction(write=True) as conn:
            rows = conn.execute("SELECT * FROM state_pending_groups WHERE channel=? AND at>?",
                                (channel, cutoff)).fetchall()
            if len(rows) > 1:
                raise StateConflict("several_pending_groups: issue a new group code and post it again")
            if not rows or rows[0]["room_ref"] != room_ref:
                raise StateNotFound("unknown_pending_group")
            code = conn.execute("SELECT label,used_at,retired_at,expires_at FROM state_owner_channel_codes "
                                "WHERE code_hash=?", (rows[0]["code_hash"],)).fetchone()
            # Another bound group never stops a pick: only this room bound already, a full
            # channel or the name taken (7.7.9 last item, step 23.1).
            refusal = self._room_refusal(conn, channel, room_ref, code["label"] if code is not None else None)
            if refusal is not None:
                raise StateConflict(refusal)
            if code is None or code["used_at"] or code["retired_at"] or datetime.fromisoformat(code["expires_at"]) <= moment:
                raise StateConflict("code_expired")
            self._bind(conn, channel, room_ref, code["label"] or self._free_label(conn, channel),
                       rows[0]["mention_prefix"], rows[0]["code_hash"], moment)
            conn.execute("DELETE FROM state_pending_groups WHERE channel=?", (channel,))
            bind_notice = owner_text.texts()["group_bind"]
            notice = self._out_row(conn, channel, room_ref, "bind_notice", bind_notice, moment)
        return {"bound": True, "channel": channel, "group_ref": room_ref, "notice": bind_notice,
                "notice_message_id": notice}

    def set_family_note(self, channel, group_ref, text):
        self.steward._owner()
        text = unicodedata.normalize("NFKC", str(text)).strip()
        if len(text) > FAMILY_LIMITS["note_chars"]:
            raise StateGraphError(f"note_too_long: at most {FAMILY_LIMITS['note_chars']} characters")
        with self.store.transaction(write=True) as conn:
            row = self._live_group(conn, channel, group_ref)
            if row is None:
                raise StateNotFound("group_not_bound")
            if text:
                conn.execute("INSERT INTO state_family_note(channel,group_ref,text,updated_at) VALUES(?,?,?,?) "
                             "ON CONFLICT(channel,group_ref) DO UPDATE SET text=excluded.text,"
                             "updated_at=excluded.updated_at", (channel, row["group_ref"], text, _now().isoformat()))
            else:
                conn.execute("DELETE FROM state_family_note WHERE channel=? AND group_ref=?",
                             (channel, row["group_ref"]))
        return {"note": text}

    def delete_family_memory(self, channel, group_ref, entry_id=None):
        """One entry (entry_id) or all of the group's (None)."""
        self.steward._owner()
        with self.store.transaction(write=True) as conn:
            row = self._live_group(conn, channel, group_ref)
            if row is None:
                raise StateNotFound("group_not_bound")
            args = [_now().isoformat(), channel, row["group_ref"]]
            sql = "UPDATE state_family_memory SET deleted_at=? WHERE channel=? AND group_ref=? AND deleted_at IS NULL"
            if entry_id is not None:
                sql += " AND entry_id=?"
                args.append(entry_id)
            deleted = conn.execute(sql, args).rowcount
        return {"deleted": deleted}

    def owner_view(self, channel=None, group_ref=None):
        """The dashboard's groups: each bound group with its members, message count and last
        time; with `channel` and `group_ref`, that one group's records too (withheld originals
        included), its family note and its family memory entries. `groups_per_channel` is the
        cap the dashboard's 「添加群」 stops at."""
        self.steward._owner()
        cutoff = kept_cutoff(_now())
        with self.store.transaction() as conn:
            groups = []
            for row in conn.execute("SELECT * FROM state_owner_groups WHERE revoked_at IS NULL ORDER BY channel"):
                key = (row["channel"], row["group_ref"])
                stats = conn.execute("SELECT COUNT(*), MAX(at) FROM state_group_messages WHERE channel=? AND group_ref=? "
                                     "AND kind<>'kept_media'", key).fetchone()
                members = [{"sender_ref": m["sender_ref"], "label": m["label"] or member_label(m["ordinal"]),
                            "named": m["label"] is not None} for m in conn.execute(
                    "SELECT * FROM state_group_members WHERE channel=? AND group_ref=? ORDER BY ordinal", key)]
                group = {"channel": row["channel"], "group_ref": row["group_ref"], "label": row["label"],
                         "mention_prefix": row["mention_prefix"], "bound_at": row["bound_at"],
                         "messages_30d": stats[0], "last_message_at": stats[1], "members": members,
                         "paused": {"reason": row["paused_reason"], "at": row["paused_at"]}
                         if row["paused_reason"] is not None else None}
                if row["channel"] != "slack":  # a Slack group has no media switch (set_group_media_keep)
                    group["media_keep"] = self._media_keep_view(conn, row, cutoff)
                if channel == row["channel"] and group_ref == row["group_ref"]:
                    # A kept medium of the last day shows as its sender and placeholder; never its ref.
                    group["messages"] = [dict(m) for m in conn.execute(
                        "SELECT message_id,direction,kind,accepted,sender_ref,sender_role,body,original,withheld_reason,"
                        "reply_to,answered_by,owner_authorized_by,at FROM state_group_messages WHERE channel=? AND group_ref=? "
                        "AND NOT (kind='kept_media' AND at<=?) ORDER BY at DESC, rowid DESC LIMIT 500", (*key, cutoff))]
                    for m in group["messages"]:
                        m["sender_label"] = (self._label_of(conn, *key, m["sender_ref"], m["sender_role"])
                                             if m["direction"] == "in" else
                                             STEWARD_NOTICE_LABEL if m["kind"] == "notice" else None)
                    note = conn.execute("SELECT text,updated_at FROM state_family_note WHERE channel=? AND group_ref=?",
                                        key).fetchone()
                    group["family_note"] = dict(note) if note else None
                    group["family_memory"] = self._entries(conn, *key)
                groups.append(group)
        return {"groups": groups, "groups_per_channel": GROUP_LIMITS["groups_per_channel"]}

    @staticmethod
    def _media_keep_view(conn, row, cutoff):
        """The dashboard's media switch of a group (design/steward-group-media.md section 9): its
        state and since when, why it waits or fell back, the failed sends, whether a purge is
        still owed, the kept media of the last day and the last purge receipt (counts only)."""
        key = (row["channel"], row["group_ref"])
        last = conn.execute("SELECT at,reason,backend_rows,rows_before,files_unlinked,files_shared,bytes_freed FROM "
                            "state_group_media_purges WHERE channel=? AND group_ref=? ORDER BY at DESC, rowid DESC LIMIT 1",
                            key).fetchone()
        kept = conn.execute("SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND group_ref=? AND "
                            "kind='kept_media' AND at>?", (*key, cutoff)).fetchone()[0]
        return {"state": row["media_keep"], "since": row["media_keep_at"], "note": row["media_keep_note"],
                "attempts": row["media_keep_attempts"], "purge_owed": row["media_purge_reason"] is not None,
                "kept_24h": kept, "last_purge": dict(last) if last else None}

    def _entries(self, conn, channel, group_ref):
        return [{"entry_id": e["entry_id"], "text": e["text"], "at": e["at"], "added_by_role": e["added_by_role"],
                 "added_by_label": self._label_of(conn, channel, group_ref, e["added_by_ref"], e["added_by_role"])}
                for e in conn.execute("SELECT * FROM state_family_memory WHERE channel=? AND group_ref=? AND "
                                      "deleted_at IS NULL ORDER BY at DESC, rowid DESC", (channel, group_ref))]

    # ---------------------------------------------------------------- the steward's host
    def _bind(self, conn, channel, group_ref, label, prefix, code_hash, moment):
        conn.execute("UPDATE state_owner_channel_codes SET used_at=? WHERE code_hash=?", (moment.isoformat(), code_hash))
        conn.execute("INSERT INTO state_owner_groups(channel,group_ref,label,mention_prefix,bound_at,revoked_at) "
                     "VALUES(?,?,?,?,?,NULL) ON CONFLICT(channel,group_ref) DO UPDATE SET label=excluded.label,"
                     "mention_prefix=excluded.mention_prefix,bound_at=excluded.bound_at,revoked_at=NULL,"
                     "paused_reason=NULL,paused_at=NULL",
                     (channel, group_ref, label, prefix, moment.isoformat()))
        # design/steward-group-media.md (R2, invariant (d)): a new binding starts with the switch
        # off (the column default) and a rebind returns it to off - binding never means storing.
        self._media_keep_reset(conn, channel, group_ref, moment, "rebind")

    def bind_owner_group(self, project_id, request_key, channel, group_ref, sender_ref, code, mention_prefix,
                         channel_message_ref=None):
        """Bind the group a group code was posted in (the bridge passes only `@prefix code`
        messages from groups not yet bound). Only the channel's bound account binds, only
        with an unused, unexpired group code of that channel, and only while the channel
        has fewer than groups_per_channel groups and this group is not bound (step 23.1). A
        refused attempt counts against nothing and is answered with nothing in the group (the
        host sends a line only for `bound`)."""
        prefix = unicodedata.normalize("NFKC", str(mention_prefix)).strip()
        if not prefix:
            raise StateGraphError("invalid_request: mention_prefix must be the @ text before the code")
        normalised = normalise_group_code(code)
        request_hash = _hash([channel, group_ref, sender_ref, normalised, prefix])
        moment = _now()
        refusal = None
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            replay = self.steward._replay(conn, "bind_owner_group", request_key, request_hash)
            if replay is not None:
                return {**replay, "duplicate": True}
            match = _GROUP_CODE.fullmatch(normalised)
            digest = group_code_hash(self._pepper(), channel, normalised) if match else None
            row = conn.execute("SELECT * FROM state_owner_channel_codes WHERE code_hash=? AND kind='group'",
                               (digest,)).fetchone() if digest else None
            if row is None or row["channel"] != channel:
                refusal = "invalid_code"
            elif row["used_at"] is not None:
                refusal = "code_used"
            elif row["retired_at"] is not None or datetime.fromisoformat(row["expires_at"]) <= moment:
                refusal = "code_expired"
            elif (refusal := self._room_refusal(conn, channel, group_ref, row["label"])) is not None:
                pass
            else:
                try:
                    require_bound(conn, channel, sender_ref)
                except StateGraphError:
                    refusal = "channel_sender_not_bound"
                    if PICK_PENDING_GROUPS:
                        conn.execute("INSERT INTO state_pending_groups(channel,room_ref,mention_prefix,code_hash,at) "
                                     "VALUES(?,?,?,?,?) ON CONFLICT(channel,room_ref) DO UPDATE SET "
                                     "mention_prefix=excluded.mention_prefix,code_hash=excluded.code_hash,at=excluded.at",
                                     (channel, group_ref, prefix, digest, moment.isoformat()))
                        refusal = "pending_owner_pick"
            if refusal is None:
                label = row["label"] or self._free_label(conn, channel)  # a code issued before names were required
                self._bind(conn, channel, group_ref, label, prefix, digest, moment)
                bind_notice = owner_text.texts()["group_bind"]
                notice = self._out_row(conn, channel, group_ref, "bind_notice", bind_notice, moment)
                result = {"bound": True, "channel": channel, "group_ref": group_ref, "label": label,
                          "mention_prefix": prefix, "notice": bind_notice, "notice_message_id": notice}
                out = self.steward._record(conn, "bind_owner_group", request_key, request_hash, result)
        if refusal is not None:
            self._log("bind refused " + refusal, channel, group_ref, sender_ref)
            raise StateGraphError(refusal)
        self._log("bound", channel, group_ref, sender_ref)
        return out

    def relay_group_message(self, project_id, request_key, channel, group_ref, sender_ref, channel_message_ref, body,
                            channel_at=None, attachments=None, kept=False, sender_name=None):
        """One @-message from the bound group: refused undated without a channel time, then
        deduplicated by its channel ref - a message this group already recorded is a duplicate
        whatever its age; only a never-recorded MENTION is held to the last fresh_minutes (else
        stale) - a kept relay is never so held, since it opens no turn, wakes nobody and spends
        no quota, so its age cannot withdraw the file a later @ must still read (section 3 of
        design/steward-group-media.md) - then stamped owner/member by code, held to the group's,
        the member's and the account's hourly bounds, stored. Answers
        {message_id, sender_role, sender_label, duplicate} - or a refusal: group_not_bound,
        undated, stale, code_in_group (a live ACCOUNT code it carries is retired, nothing of
        the body is kept, nothing is answered), group_quota / member_quota (with notice and
        notice_message_id when the hour's one notice is due), group_quota_account. A message
        that is exactly the sender's reply to a confirmation of theirs in this group (step 24,
        7.8.9) is decided before the quotas: the answer then carries `confirmation` and, when
        the group's send budget allows, `confirmation_line` (and its message id) for the host
        to send. `attachments` (step 24.2, 7.8.12) is the metadata of the message's files, kept
        in the row's attachments_json (core.media_types); never a byte or a name. A duplicate
        whose kept files the library re-stored with new refs moves that row's attachments_json
        with them - same shape only - and never its message_id, at or accepted.

        `kept` (design/steward-group-media.md section 3, owner 2026-11-23): the message did NOT
        call the steward and carries files. It is recorded only while the group's media switch
        is on (else media_keep_off, and no row), as ONE row of kind 'kept_media' (accepted 0)
        with the sender's member row: not a question - none of the hourly windows counts it, it
        decides no confirmation and yields no quota notice; a mention turn's `recent` lists it
        for one day. Its `channel_at` may be any age: the fresh_minutes stale gate is the
        mention's alone (the duplicate branch above already says why age cannot decide).

        `sender_name` (the owner's ruling of 2026-11-23, 「让微信桥带上发送者昵称/微信id」) is the
        name the channel carried for this sender - the bridge's `sender_name`, the member's
        WeChat nickname. It becomes the member row's label (`member_name`: trimmed, one line,
        at most MEMBER_NAME_CHARS) so `_label_of` makes the group's recent/kept rows and the
        dashboard name the member by it, and a name the OWNER gave is never overwritten. No
        name (None, blank, not text) changes nothing: the member keeps the 成员X alias. The
        name is group-visible labelling only - it is never part of the row's body, a log line
        or an answer."""
        if channel not in CHANNELS:
            raise StateGraphError("invalid_channel")
        _require_utf8("body", body, "invalid_body")
        if not isinstance(body, str) or not body.strip():
            raise StateGraphError("empty_body: body must be nonempty text")
        size = len(body.encode("utf-8"))
        if size > BODY_MAX_BYTES:
            raise StateGraphError(f"body_too_long: {size} bytes; at most {BODY_MAX_BYTES} bytes")
        refuse_credential_body(body)
        carried = member_name(sender_name)
        files = media_types.normalise_attachments(attachments)
        if kept and not files:
            raise StateGraphError("invalid_request: a kept message carries its files")
        written = _written_at(channel_at)
        moment = _now()
        answer = None
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            group_row = self._live_group(conn, channel, group_ref)
            if group_row is None:
                answer = {"refused": "group_not_bound"}
            elif written is None:
                answer = {"refused": "undated"}
            if answer is None:
                # A replay of a message this group already recorded is a duplicate whatever its
                # age: deciding staleness first would withdraw media kept for a recorded message
                # that the bridge re-delivers after a restart.
                seen = conn.execute("SELECT message_id,accepted,sender_role,attachments_json "
                                    "FROM state_group_messages "
                                    "WHERE direction='in' AND channel=? AND group_ref=? AND channel_message_ref=?",
                                    (channel, group_ref, channel_message_ref)).fetchone()
                if seen is not None:
                    # The media library, not this row, owns a kept file's bytes. After it loses
                    # them (the withdraw before iss-00f3ae7d59664341) a replay re-stores the file
                    # and mints a NEW ref, so the row follows it: same shape only (as many
                    # entries, the same kind and mime each, every one a nonempty ref), and then
                    # the new attachments_json on this same row. Identical refs write nothing; a
                    # different shape writes nothing at all rather than half a row. The row's
                    # message_id, at and accepted never change.
                    stored = json.loads(seen["attachments_json"] or "null")
                    follow = None
                    if kept and files and isinstance(stored, list) and len(stored) == len(files) and all(
                            isinstance(old, dict) and isinstance(old.get("ref"), str) and old["ref"]
                            and isinstance(new.get("ref"), str) and new["ref"]
                            and old.get("kind") == new["kind"] and old.get("mime") == new.get("mime")
                            for old, new in zip(stored, files)):
                        if [old["ref"] for old in stored] != [new["ref"] for new in files]:
                            follow = json.dumps(files)
                    if follow is not None:
                        conn.execute("UPDATE state_group_messages SET attachments_json=? WHERE message_id=?",
                                     (follow, seen["message_id"]))
                    return {"duplicate": True, "message_id": seen["message_id"],
                            "accepted": bool(seen["accepted"])}
                # The freshness gate is the mention's alone: a kept relay opens no turn, so the
                # age of its channel_at must not refuse it - a refusal makes the host withdraw
                # the bytes it just stored, and the later @ could never read the file.
                if not kept and moment - written > timedelta(minutes=GROUP_LIMITS["fresh_minutes"]):
                    answer = {"refused": "stale"}
            if answer is not None:
                self._log("message dropped " + answer["refused"], channel, group_ref, sender_ref, size)
                return answer
            if kept and group_row["media_keep"] != "on":
                # The authoritative half of the store gate: only a group whose switch is on (its
                # notice sent) keeps an un-mentioned file; the host takes back what it stored.
                self._log("message dropped media_keep_off", channel, group_ref, sender_ref, size)
                return {"refused": "media_keep_off"}
            message_id = "gmsg-" + secrets.token_hex(10)

            def keep(kind, accepted=0, role=None, text=None):
                conn.execute("INSERT INTO state_group_messages(message_id,channel,group_ref,direction,kind,accepted,"
                             "sender_ref,sender_role,channel_message_ref,body,at,attachments_json) "
                             "VALUES(?,?,?,'in',?,?,?,?,?,?,?,?)",
                             (message_id, channel, group_ref, kind, accepted, sender_ref, role, channel_message_ref,
                              text, moment.isoformat(), json.dumps(files) if files and text is not None else None))
            # A live ACCOUNT code in a group message: whoever has it for 10 minutes becomes the
            # owner, so it is retired and the body is never kept (7.7.9). Group codes travel the
            # bind path only.
            live = self.channels.code_in_text(conn, body, moment) if digit_windows(body) else None
            if live is not None:
                conn.execute("UPDATE state_owner_channel_codes SET retired_at=? WHERE code_hash=? AND used_at IS NULL "
                             "AND retired_at IS NULL", (moment.isoformat(), live["code_hash"]))
                keep("code_retired")
                self._log("account code retired: posted in the group", channel, group_ref, sender_ref)
                return {"refused": "code_in_group"}
            account = conn.execute("SELECT sender_ref FROM state_owner_channels WHERE channel=? AND revoked_at IS NULL",
                                   (channel,)).fetchone()
            role = "owner" if account is not None and account[0] == sender_ref else "member"
            label = self._member(conn, channel, group_ref, sender_ref, role, carried)
            if kept:
                keep("kept_media", role=role, text=body)
                self._retain(conn, moment)
                self._log("message kept", channel, group_ref, sender_ref, size)
                return {"message_id": message_id, "sender_role": role, "sender_label": label, "kept": True,
                        "duplicate": False}
            hour = (moment - timedelta(hours=1)).isoformat()
            # The account's outbound cap comes first: past it nothing can go out, so the message
            # decides no confirmation either (a reply's record stays pending; review F1/F2).
            sent = self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND direction='out' "
                               "AND at>?", (channel, hour))
            if sent >= GROUP_LIMITS["account_out_per_hour"]:
                keep("over_quota", role=role)
                self._log("group_quota_account", channel, group_ref, sender_ref, size)
                return {"refused": "group_quota_account", "sender_role": role}
            # Step 24 (7.8.9 step 4): the exact reply to a pending confirmation of this sender in
            # this group, decided in this transaction and before the group and member quotas. A
            # reply that confirmed is a question past those quotas too: it must wake the steward
            # that runs it, or the group's 「正在执行」 line would be false.
            decided = confirmations.match_reply(conn, body, channel=channel, sender_ref=sender_ref,
                                                conversation_ref=group_ref, written_at=written, message_id=message_id)
            extra = {}
            if decided is not None:
                extra["confirmation"] = decided
                if self.send_refusal(conn, channel, group_ref, moment) is None:
                    line = confirmation_line(decided["outcome"], decided["code"])
                    extra.update(confirmation_line=line, confirmation_line_message_id=self._out_row(
                        conn, channel, group_ref, "confirmation_line", line, moment))
            asked = self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND group_ref=? AND "
                                "direction='in' AND accepted=1 AND at>?", (channel, group_ref, hour))
            mine = self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND group_ref=? AND "
                               "direction='in' AND accepted=1 AND sender_ref=? AND at>?",
                               (channel, group_ref, sender_ref, hour))
            over = ("group_quota" if asked >= GROUP_LIMITS["group_per_hour"]
                    else "member_quota" if role == "member" and mine >= GROUP_LIMITS["member_per_hour"] else None)
            if over and (decided or {}).get("outcome") != "confirmed":
                keep("over_quota", role=role)
                self._log(over, channel, group_ref, sender_ref, size)
                notices = self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND group_ref=? "
                                      "AND direction='out' AND kind='quota_notice' AND at>?", (channel, group_ref, hour))
                result = {"refused": over, "sender_role": role, **extra}
                if notices < GROUP_LIMITS["notice_per_hour"]:
                    quota = owner_text.texts()["group_quota"]
                    result.update(notice=quota, notice_message_id=self._out_row(
                        conn, channel, group_ref, "quota_notice", quota, moment))
                return result
            keep("question", accepted=1, role=role, text=body)
            self._retain(conn, moment)
        self._log("message accepted", channel, group_ref, sender_ref, size)
        return {"message_id": message_id, "sender_role": role, "sender_label": label, "duplicate": False, **extra}

    def exit_check(self, conn, text, moment):
        """The reason a reply may not go to the group, or None (7.7.7): a live code of
        either kind (the code is retired: it is no longer secret), any non-public
        project's id or title, a host path."""
        live = self.channels.code_in_text(conn, text, moment) if digit_windows(text) else None
        if live is not None:
            conn.execute("UPDATE state_owner_channel_codes SET retired_at=? WHERE code_hash=?",
                         (moment.isoformat(), live["code_hash"]))
            return "live_code"
        squeezed = normalise_group_code(text)
        candidates = {m.group(0) for m in (_GROUP_CODE.match(squeezed, i) for i in range(len(squeezed))) if m}
        if candidates:
            groups = self._live_group_codes(conn, moment)
            if groups:
                pepper = self._pepper()
                for code in candidates:
                    for channel in CHANNELS:
                        digest = group_code_hash(pepper, channel, code)
                        if groups.get(digest) == channel:
                            conn.execute("UPDATE state_owner_channel_codes SET retired_at=? WHERE code_hash=?",
                                         (moment.isoformat(), digest))
                            return "live_code"
        folded = unicodedata.normalize("NFKC", text).casefold()
        for term in private_terms(conn):
            if (folded.find(term) >= 0 and len(term) >= 2) if _cjk(term) else _ascii_word(term, folded):
                return "private_project"
        bare = _WEB_URL.sub(" ", folded)
        if any(path in bare for path in _PATHS):
            return "host_path"
        return None

    def post_group_reply(self, project_id, request_key, question_id, body, turn, also_answers=None):
        """The steward's last words of a group turn, posted by its HOST to the group the
        question came from (never a group the caller names), and only when that question is
        unanswered and was taken by this `turn` (set_steward_turn_audience stamped it), else
        not_this_turns_question and nothing is posted (7.7.7, review P3: with two groups a
        wrong question id would send B's answer into A). The exit check runs here, in
        this transaction; a withheld reply keeps its original for the owner and the group
        gets core.owner_text group_withheld. In the same transaction the owner's conversation gets one line
        code writes (withheld_owner_line: this group's name and the kind, never the reply),
        a steward message the host mirrors like any other (`owner_notice`), at most
        withheld_owner_lines_per_hour per group (r44w). Formatted as one WeChat message: 「first 20 characters of the
        question」 on the first line, at most reply_chars in all, cut with '…' - on Slack
        (7.7.19, D8) without the quote line, the reply going into the asker's thread instead:
        `reply_to_ref` is the question's channel ref, for the plugin to thread under. Answered
        once per request_key: the replay returns the first answer.

        A question this turn never stamped - one its recorded audience left out of question_ids,
        such as an id past the first 20 (director 602 defect 1) - is judged once more by the
        audience record of THIS turn (`_stamp_late`), within bounds, before it is refused. A lost
        stamping request is not this fallback's case: the stamping is the same request and
        transaction as the audience record, so a turn whose request was lost has no record here;
        the host's retry of that request (record()) covers it."""
        _require_utf8("body", body, "invalid_body")
        if not isinstance(body, str) or not body.strip():
            raise StateGraphError("empty_body")
        others = [i for i in (also_answers or []) if isinstance(i, str) and i != question_id][:10]
        request_hash = _hash([question_id, body, others])
        moment = _now()
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            replay = self.steward._replay(conn, "post_group_reply", request_key, request_hash)
            if replay is not None:
                return {**replay, "duplicate": True}
            question = conn.execute("SELECT * FROM state_group_messages WHERE message_id=? AND direction='in' "
                                    "AND accepted=1", (question_id,)).fetchone()
            if question is None:
                raise StateNotFound("unknown_question")
            if question["turn"] is None and self._stamp_late(conn, str(turn), [question_id, *others]):
                question = conn.execute("SELECT * FROM state_group_messages WHERE message_id=?", (question_id,)).fetchone()
            if question["turn"] is None or question["turn"] != str(turn) or question["answered_by"] is not None:
                raise StateConflict("not_this_turns_question: that question is not an unanswered question of this turn")
            channel, group = question["channel"], question["group_ref"]
            if self._live_group(conn, channel, group) is None:
                raise StateConflict("group_not_bound")
            reason = self.exit_check(conn, body, moment)
            # Slack threads the reply under its question (D8); WeChat quotes the question instead.
            quote = "" if channel == "slack" else "「" + "".join(question["body"].split())[:20] + "」\n"
            text = (owner_text.texts()["group_withheld"] if reason else body.strip())
            room = GROUP_LIMITS["reply_chars"] - len(quote)
            text = quote + (text if len(text) <= room else text[:room - 1] + "…")
            message_id = self._out_row(conn, channel, group, "reply", text, moment, reply_to=question_id,
                                       original=body if reason else None, reason=reason, request_key=request_key)
            notice = self._withheld_owner_notice(conn, channel, group, message_id, reason, moment) if reason else None
            for other in [question_id, *others]:
                conn.execute("UPDATE state_group_messages SET answered_by=? WHERE message_id=? AND channel=? AND "
                             "group_ref=? AND direction='in' AND answered_by IS NULL AND turn=?",
                             (message_id, other, channel, group, str(turn)))
            result = {"message_id": message_id, "channel": channel, "group_ref": group, "text": text,
                      "withheld": bool(reason), "reply_to_ref": question["channel_message_ref"],
                      **({"owner_notice": notice} if notice else {})}
            self._retain(conn, moment)
            out = self.steward._record(conn, "post_group_reply", request_key, request_hash, result)
        if reason:
            self._log("reply withheld " + reason, channel, group, None, len(body.encode("utf-8")))
        return out

    def _stamp_late(self, conn, turn, ids):
        """The bounded fallback for a question a recorded turn left out of its question_ids (director
        602 defect 1; e.g. an id past the first 20 - a lost stamping request leaves no audience
        record for the turn, so nothing here, and is covered by the host's retry of record()):
        stamps with `turn` those of `ids` still unstamped and unanswered that the
        audience record of THIS turn covers - a group audience naming the question's own group
        (bound now), the question's sender among the turn's recorded senders, relayed before the
        turn was recorded and at most fresh_minutes before it. Never a question of another group
        or another turn (review P3 stands); the number stamped."""
        row = conn.execute("SELECT * FROM state_steward_turn_audience WHERE id=1 AND turn=? AND audience='group'",
                           (turn,)).fetchone()
        senders = [r for r in json.loads(row["sender_refs_json"]) if isinstance(r, str)] if row is not None else []
        ids = [i for i in ids if isinstance(i, str) and i]
        if row is None or not senders or not ids or self._live_group(conn, row["channel"], row["group_ref"]) is None:
            return 0
        recorded = datetime.fromisoformat(row["at"])
        stamped = conn.execute(
            f"UPDATE state_group_messages SET turn=? WHERE message_id IN ({','.join('?' * len(ids))}) AND channel=? AND "
            f"group_ref=? AND direction='in' AND accepted=1 AND answered_by IS NULL AND turn IS NULL AND sender_ref IN "
            f"({','.join('?' * len(senders))}) AND at<=? AND at>=?",
            (turn, *ids, row["channel"], row["group_ref"], *senders, recorded.isoformat(),
             (recorded - timedelta(minutes=GROUP_LIMITS["fresh_minutes"])).isoformat())).rowcount
        if stamped:
            self._log(f"reply question stamped late ({stamped})", row["channel"], row["group_ref"], None)
        return stamped

    def _withheld_owner_notice(self, conn, channel, group, message_id, reason, moment):
        """The owner's half of a withheld group reply (r44w, 7.7.7): one steward message in
        the owner's conversation naming this group and the kind (core.owner_text withheld_<kind>), in
        the caller's transaction, recorded on the withheld row; None once this group has had
        withheld_owner_lines_per_hour of them this hour. Never sent into the group."""
        hour = (moment - timedelta(hours=1)).isoformat()
        if self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND group_ref=? AND "
                       "direction='out' AND owner_notice IS NOT NULL AND at>?",
                       (channel, group, hour)) >= GROUP_LIMITS["withheld_owner_lines_per_hour"]:
            return None
        label = self._live_group(conn, channel, group)["label"] or DEFAULT_GROUP_LABEL
        t = owner_text.texts()
        body = t["withheld_owner_line"].format(group=label, reason=t["withheld_" + reason])
        notice_id = str(uuid4())
        conn.execute("INSERT INTO driver_inbox_messages(message_id,thread_id,sender_driver_id,project_id,kind,"
                     "delivery_mode,subject,body,refs_json,reply_to_message_id,created_at,audience) "
                     "VALUES(?,?,?,?,'note','transient',?,?,'{}',NULL,?,'user')",
                     (notice_id, notice_id, self.driver_id, steward_project(), WITHHELD_OWNER_SUBJECT, body,
                      moment.isoformat()))
        conn.execute("UPDATE state_group_messages SET owner_notice=? WHERE message_id=?", (notice_id, message_id))
        return {"message_id": notice_id, "body": body}

    def post_group_notice(self, project_id, request_key, schedule_id, due_at):
        """A group reminder that fired, posted by the steward's HOST (step 25 C11, 7.9.4). The
        text and the group come from the schedule row, never from the call. In ONE transaction:
        the row fired for exactly this due time (`last_due_at`), is a family_group reminder
        and is not deleted (else not_fired; a once row is disabled by its fire, so `enabled` is
        not read); the binding it recorded (channel, group_ref, bound_at) still stands (else
        group_unbound, and the row is disabled); the exit check passes (else withheld, with the
        kind); the group has had fewer than group_notices_per_hour reminders this hour (else
        group_notice_budget) and the account fewer than account_out_per_hour outbound messages
        (else group_quota_account). Then one outbound row (kind 'notice'); no State event. A
        refusal posts nothing and is answered as {refused, reason?, title}: the host tells the
        owner, never retries. Answered once per request_key (the replay says duplicate)."""
        try:
            due = datetime.fromisoformat(due_at)
        except (TypeError, ValueError):
            raise StateGraphError("invalid_request: due_at must be an ISO 8601 time") from None
        if due.tzinfo is None:
            raise StateGraphError("invalid_request: due_at must carry its UTC offset")
        request_hash = _hash([schedule_id, due_at])
        moment = _now()
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            replay = self.steward._replay(conn, "post_group_notice", request_key, request_hash)
            if replay is not None:
                return {**replay, "duplicate": True}
            row = conn.execute("SELECT * FROM state_steward_schedules WHERE schedule_id=?", (schedule_id,)).fetchone()
            refused, detail = None, None
            if (row is None or row["deleted_at"] is not None or row["target"] != "family_group"
                    or not row["last_due_at"] or datetime.fromisoformat(row["last_due_at"]) != due):
                refused = "not_fired"
            else:
                channel, group = row["target_channel"], row["target_group_ref"]
                live = conn.execute("SELECT 1 FROM state_owner_groups WHERE channel=? AND group_ref=? AND bound_at=? "
                                    "AND revoked_at IS NULL", (channel, group, row["target_bound_at"])).fetchone()
                hour = (moment - timedelta(hours=1)).isoformat()
                if live is None:
                    refused = "group_unbound"
                    conn.execute("UPDATE state_steward_schedules SET version=version+1,enabled=0,next_run_at=NULL,"
                                 "updated_by='steward',updated_at=? WHERE schedule_id=?", (moment.isoformat(), schedule_id))
                    self.steward._schedule_changed(conn, schedule_id)
                elif (detail := self.exit_check(conn, row["instruction"], moment)) is not None:
                    refused = "withheld"
                elif self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND group_ref=? AND "
                                 "direction='out' AND kind='notice' AND at>?",
                                 (channel, group, hour)) >= GROUP_LIMITS["group_notices_per_hour"]:
                    refused = "group_notice_budget"
                elif self._count(conn, "SELECT COUNT(*) FROM state_group_messages WHERE channel=? AND direction='out' "
                                 "AND at>?", (channel, hour)) >= GROUP_LIMITS["account_out_per_hour"]:
                    refused = "group_quota_account"
            title = row["title"] if row is not None else None
            if refused is not None:
                result = {"refused": refused, "title": title, **({"reason": detail} if detail else {})}
            else:
                body = row["instruction"].strip()
                message_id = self._out_row(conn, channel, group, "notice", body, moment, request_key=request_key)
                self._retain(conn, moment)
                result = {"posted": True, "message_id": message_id, "channel": channel, "group_ref": group,
                          "text": body, "title": title}
            out = self.steward._record(conn, "post_group_notice", request_key, request_hash, result)
        if refused == "group_unbound":
            self.steward._notify()
        if refused is not None:
            self._log("notice refused " + refused, row["target_channel"] if row is not None else None,
                      row["target_group_ref"] if row is not None else None, None)
        else:
            self._log("notice posted", channel, group, None, len(body.encode("utf-8")))
        return out

    # Exit-check reasons an owner-confirmed file's caption is exempt from (design owner-group-send r3
    # section 3 item 4): crossing out of the private conversation is what the owner confirmed. A
    # live code is still refused - and retired by exit_check itself.
    OWNER_EXEMPT_REASONS = frozenset({"private_project", "host_path"})

    def post_owner_group_media(self, project_id, request_key, turn, kind, group, ref, caption=None):
        """Owner 2026-11-29 (design owner-group-send r3): one file of the owner's library the owner
        CONFIRMED in the private chat (request_confirmation of send_media with group, then
        run_confirmed) goes into the bound group named `group`. In one transaction: the recorded
        turn is this owner turn (else owner_turn_only); `group` names exactly one bound group
        (group_unbound / group_ambiguous); the caption passes the exit check except
        OWNER_EXEMPT_REASONS (a live code: withheld, and retired); the group's send budget and the
        account's cap allow one more; and the confirmed host record of exactly this call (ref,
        group, caption), armed in this turn, is consumed (else confirmation_required). Then one
        outbound row of kind 'media' naming the owner's confirming reply (owner_authorized_by).
        The host sends the file through the channel after this answer. Answered once per
        request_key."""
        from core import state_steward_confirmations as confirmations
        if kind not in media_types.KINDS:
            raise StateGraphError("invalid_request: kind is image, voice or file")
        for name, value in (("group", group), ("ref", ref)):
            if not isinstance(value, str) or not value:
                raise StateGraphError(f"invalid_request: {name} is required")
        if caption is not None:
            _require_utf8("caption", caption, "invalid_request")
            caption = caption.strip() or None
        arguments = {"ref": ref, "group": group, **({"caption": caption} if caption is not None else {})}
        request_hash = _hash([turn, kind, group, ref, caption])
        moment = _now()
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            replay = self.steward._replay(conn, "post_owner_group_media", request_key, request_hash)
            if replay is not None:
                return {**replay, "duplicate": True}
            recorded = conn.execute("SELECT * FROM state_steward_turn_audience WHERE id=1").fetchone()
            if recorded is None or recorded["audience"] != "owner" or not isinstance(turn, str) or recorded["turn"] != turn:
                raise StateGraphError("owner_turn_only: a file goes to a group from the owner's own conversation turn only")
            rows = conn.execute("SELECT channel, group_ref FROM state_owner_groups WHERE label=? AND revoked_at IS NULL",
                                (group,)).fetchall()
            if len(rows) != 1:
                raise StateGraphError("group_unbound: no bound group has this name" if not rows
                                      else "group_ambiguous: several bound groups have this name")
            channel, group_ref = rows[0]["channel"], rows[0]["group_ref"]
            reason = self.exit_check(conn, caption, moment) if caption else None
            if reason in self.OWNER_EXEMPT_REASONS:
                reason = None
            refused = "withheld" if reason else self.send_refusal(conn, channel, group_ref, moment)
            taken = None if refused else confirmations.consume_host(conn, "send_media", arguments)
            if refused is not None:
                result = {"refused": refused, **({"reason": reason} if reason else {})}
            elif taken is None:
                result = {"refused": "confirmation_required",
                          "reason": "no confirmed and armed send_media of exactly this file, group and caption in this turn"}
            else:
                body = caption or {"image": "[图片]", "voice": "[语音]", "file": "[文件]"}[kind]
                message_id = self._out_row(conn, channel, group_ref, "media", body, moment, request_key=request_key)
                conn.execute("UPDATE state_group_messages SET owner_authorized_by=? WHERE message_id=?",
                             (taken["confirm_message_ref"], message_id))
                self._retain(conn, moment)
                result = {"posted": True, "message_id": message_id, "channel": channel, "group_ref": group_ref,
                          "group": group, "code": taken["code"], "owner_authorized_by": taken["confirm_message_ref"],
                          **({"caption": caption} if caption else {})}
            out = self.steward._record(conn, "post_owner_group_media", request_key, request_hash, result)
        self._log("owner media " + (result.get("refused") or "posted"), channel, group_ref, None)
        return out

    def post_group_media(self, project_id, request_key, turn, kind=None, caption=None, check_only=False, text=None):
        """Step 24.2 (design-steward 7.8.12, 7.8.9): one file the steward's send_media sends
        into the group of the turn its HOST names (the recorded audience; never a group the
        call names). In one transaction: the turn is the recorded one and its group is bound
        (else media_group_turn_only), the caption passes the exit check (else withheld, with
        the kind), the group's send budget and the account's cap allow one more (else
        group_send_budget / group_quota_account). Then one outbound row of kind 'media' (a
        GROUP_SEND_KINDS kind) whose body is the caption or the placeholder; no State event.
        The host sends the file through the channel after this answer. Answered once per
        request_key.

        check_only (review F2): the same judgement - recorded turn, caption exit check, send
        budget - answered {may_post: true} or {refused}, BEFORE the host fetches or stores a
        file: no outbound row, no budget used, nothing recorded for request_key (the send
        itself is judged again, authoritatively, by the call without check_only). kind may be
        omitted (a url's type is known only once fetched). A live code in the caption is
        retired here as by every exit check: the model has already seen it.

        text (step 24.2d, design-steward 7.8.12c "九"; check_only only, at most TEXT_CHECK_BYTES
        of UTF-8): the title and body of a file the steward's make_document is about to make in
        this group's turn, run through the same exit check before anything is made - its reason
        answers withheld like a caption's. Nothing of it is stored."""
        if not (check_only and kind is None) and kind not in media_types.KINDS:
            raise StateGraphError("invalid_request: kind is image, voice or file")
        if text is not None:
            if not check_only:
                raise StateGraphError("invalid_request: text is checked only with check_only")
            _require_utf8("text", text, "invalid_request")
            if len(text.encode("utf-8")) > TEXT_CHECK_BYTES:
                raise StateGraphError(f"invalid_request: text is at most {TEXT_CHECK_BYTES} bytes")
        if caption is not None:
            _require_utf8("caption", caption, "invalid_request")
            caption = caption.strip() or None
        request_hash = _hash([turn, kind, caption] + ([text] if text is not None else []))
        moment = _now()
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            replay = None if check_only else self.steward._replay(conn, "post_group_media", request_key, request_hash)
            if replay is not None:
                return {**replay, "duplicate": True}
            row = self.group_turn(conn, turn, "media_group_turn_only")
            channel, group = row["channel"], row["group_ref"]
            reason = self.exit_check(conn, caption, moment) if caption else None
            if reason is None and text:
                reason = self.exit_check(conn, text, moment)
            refused = "withheld" if reason else self.send_refusal(conn, channel, group, moment)
            if check_only:
                out = {"refused": refused, **({"reason": reason} if reason else {})} if refused else {"may_post": True}
            elif refused is not None:
                result = {"refused": refused, **({"reason": reason} if reason else {})}
            else:
                body = caption or {"image": "[图片]", "voice": "[语音]", "file": "[文件]"}[kind]
                message_id = self._out_row(conn, channel, group, "media", body, moment, request_key=request_key)
                self._retain(conn, moment)
                result = {"posted": True, "message_id": message_id, "channel": channel, "group_ref": group,
                          **({"caption": caption} if caption else {})}
            if not check_only:
                out = self.steward._record(conn, "post_group_media", request_key, request_hash, result)
        self._log("media " + ("check " if check_only else "") + (refused or ("may post" if check_only else "posted")),
                  channel, group, None)
        return out

    # ---------------------------------------------------------------- the media switch (host side)
    def group_media_notice(self, project_id, request_key, channel, group_ref, epoch, notice, phase, channel_down=False,
                           reason=None):
        """The host's post of a media-switch notice (design/steward-group-media.md section 2):
        the switch is ON only once the on-notice was SENT (director 640 (c)).

        phase 'check' is a dry run before the send: no row, no budget, nothing recorded for the
        key. It answers {may_post: true, text} only for a live group in the state this notice
        is owed in (on_pending for 'on', off_notice for 'off'), at exactly this epoch, with no
        purge receipt still owed and the group send budget open; otherwise {refused} -
        superseded, or one this transaction writes as the switch's note without counting an
        attempt: channel_down (the host saw its channel down: no send is attempted),
        purge_owed, group_send_budget, group_quota_account.

        phase 'sent', called only after the channel took the line: one outbound row
        (kind media_notice, the constant's words) and, at this epoch, on_pending -> on or
        off_notice -> off. An on-notice that went out after the owner turned the switch off
        (now 'off') makes it off_notice, so the group reads that it is off again. Any other
        mismatch answers superseded and changes no state. Answered once per request_key - except
        an on-notice at its epoch while a purge is still owed: {refused: purge_owed}, nothing
        written and nothing recorded, so the same commit succeeds once the receipt is in.

        phase 'failed', called only when a send was attempted and failed: one more attempt; the
        MEDIA_NOTICE_ATTEMPTS-th falls back to off with the note notice_not_sent. An optional
        `reason` for that phase is the send's own code, not prose: a string kept to 40 characters
        with control characters replaced, stored as this group's media_keep_note on the earlier
        failures so a switch still owed names its cause. A missing reason leaves the note as it
        was; the last attempt always keeps notice_not_sent."""
        if phase == "failed" and isinstance(reason, str):
            reason = "".join(char if char.isprintable() else "_" for char in reason)[:40] or None
        else:
            reason = None
        text = owner_text.texts()["group_media_on" if notice == "on" else "group_media_off"]
        owed = "on_pending" if notice == "on" else "off_notice"
        request_hash = _hash([channel, group_ref, epoch, notice, phase])
        moment = _now()
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            if phase != "check":
                replay = self.steward._replay(conn, "group_media_notice", request_key, request_hash)
                if replay is not None:
                    return {**replay, "duplicate": True}
            row = self._live_group(conn, channel, group_ref)
            current = row is not None and row["media_keep"] == owed and row["media_keep_at"] == epoch
            if phase == "check":
                if not current:
                    out = {"refused": "superseded"}
                else:
                    refused = ("channel_down" if channel_down else "purge_owed" if row["media_purge_reason"] is not None
                               else self.send_refusal(conn, channel, group_ref, moment))
                    conn.execute("UPDATE state_owner_groups SET media_keep_note=? WHERE channel=? AND group_ref=?",
                                 (refused, channel, group_ref))
                    out = {"refused": refused} if refused else {"may_post": True, "text": text}
                self._log(f"media notice {notice} check {out.get('refused') or 'may post'}", channel, group_ref, None)
                return out
            if phase == "sent" and current and notice == "on" and row["media_purge_reason"] is not None:
                # The switch never turns on while a purge is owed (once on, the debt's kept copies
                # would be taken for this period's): nothing is written or recorded for the key,
                # and the host keeps the commit and asks again after its sweep recorded the receipt.
                self._log("media notice on sent -> purge_owed", channel, group_ref, None)
                return {"refused": "purge_owed"}
            if phase == "sent":
                if row is None:
                    result = {"superseded": True}
                else:
                    # The line went out: the record says so and the budget counts it, whatever
                    # the switch did meanwhile.
                    message_id = self._out_row(conn, channel, group_ref, "media_notice", text, moment,
                                               request_key=request_key)
                    state = row["media_keep"]
                    if current and notice == "on":
                        state = "on"
                        self._media_keep_set(conn, channel, group_ref, state, moment)
                    elif current:
                        state = "off"  # the purge was recorded before the check let it through
                        conn.execute("UPDATE state_owner_groups SET media_keep='off', media_keep_attempts=0, "
                                     "media_keep_note=NULL WHERE channel=? AND group_ref=?", (channel, group_ref))
                    elif notice == "on" and state == "off":
                        state = "off_notice"
                        self._media_keep_set(conn, channel, group_ref, state, moment, purge="off", purge_rows=0)
                    result = {"sent": True, "message_id": message_id, "state": state,
                              **({} if current or state == "off_notice" else {"superseded": True})}
                    self._retain(conn, moment)
            elif not current:
                result = {"superseded": True}
            else:
                attempts = row["media_keep_attempts"] + 1
                if attempts >= MEDIA_NOTICE_ATTEMPTS:
                    conn.execute("UPDATE state_owner_groups SET media_keep='off', media_keep_attempts=?, "
                                 "media_keep_note='notice_not_sent' WHERE channel=? AND group_ref=?",
                                 (attempts, channel, group_ref))
                    result = {"attempts": attempts, "state": "off"}
                else:
                    if reason is None:
                        conn.execute("UPDATE state_owner_groups SET media_keep_attempts=? WHERE channel=? AND group_ref=?",
                                     (attempts, channel, group_ref))
                    else:
                        conn.execute("UPDATE state_owner_groups SET media_keep_attempts=?, media_keep_note=? "
                                     "WHERE channel=? AND group_ref=?", (attempts, reason, channel, group_ref))
                    result = {"attempts": attempts, "state": owed}
            out = self.steward._record(conn, "group_media_notice", request_key, request_hash, result)
        self._log(f"media notice {notice} {phase} -> {result.get('state', 'superseded')}", channel, group_ref, None)
        return out

    def record_group_media_purge(self, project_id, request_key, channel, group_ref, epoch, receipt):
        """The witness of a purge of a group's kept media (design/steward-group-media.md section
        6, modelled on a bundle release): the host purged the library's kept rows of the group
        and their files (purgeKept) and hands in the receipt; a receipt that does not close
        (rows_after != 0) is refused purge_incomplete and nothing is recorded. One ledger row
        is APPENDED (counts only - never a ref, a sha or a name), with the reason of the
        transition that owed it and the backend rows it deleted. At the owed epoch the purge is
        settled (media_purged_at), and only then may a notice of this group be posted; a receipt
        of an older epoch is appended as superseded and settles nothing. Answered once per
        request_key."""
        if receipt["rows_after"] != 0:
            raise StateGraphError("purge_incomplete: kept rows are left; purge again")
        request_hash = _hash([channel, group_ref, epoch, receipt])
        moment = _now()
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            replay = self.steward._replay(conn, "record_group_media_purge", request_key, request_hash)
            if replay is not None:
                return {**replay, "duplicate": True}
            row = conn.execute("SELECT * FROM state_owner_groups WHERE channel=? AND group_ref=?",
                               (channel, group_ref)).fetchone()
            if row is None:
                raise StateNotFound("unknown_group")
            current = row["media_keep_at"] == epoch and row["media_purge_reason"] is not None
            purge_id = "gpurge-" + secrets.token_hex(8)
            conn.execute("INSERT INTO state_group_media_purges(purge_id,channel,group_ref,epoch,reason,backend_rows,"
                         "rows_before,rows_after,files_unlinked,files_shared,bytes_freed,at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (purge_id, channel, group_ref, epoch, row["media_purge_reason"] if current else "superseded",
                          row["media_purge_rows"] if current else 0, receipt["rows_before"], receipt["rows_after"],
                          receipt["files_unlinked"], receipt["files_shared"], receipt["bytes_freed"], moment.isoformat()))
            if current:
                conn.execute("UPDATE state_owner_groups SET media_purged_at=?, media_purge_reason=NULL, media_purge_rows=0, "
                             "media_keep_note=CASE WHEN media_keep_note='purge_owed' THEN NULL ELSE media_keep_note END "
                             "WHERE channel=? AND group_ref=?", (epoch, channel, group_ref))
            self._retain(conn, moment)
            result = {"recorded": True, "purge_id": purge_id, "settled": current}
            out = self.steward._record(conn, "record_group_media_purge", request_key, request_hash, result)
        self._log("media purge recorded" + ("" if current else " (superseded)"), channel, group_ref, None)
        return out

    def expire_group_media(self, project_id):
        """The host's hourly sweep of kept media rows past limits.kept_hours (design
        steward-group-media.md section 4), so a quiet group's rows do not linger until its next
        write; every write path's _retain does the same."""
        moment = _now()
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            deleted = conn.execute("DELETE FROM state_group_messages WHERE kind='kept_media' AND at<=?",
                                   (kept_cutoff(moment),)).rowcount
        return {"deleted": deleted}

    def set_steward_turn_audience(self, project_id, turn, audience, group=None, sender_refs=None, question_ids=None):
        """The steward's host records whose turn this is, before the turn's first step runs
        (7.7.3 item 5). One row, overwritten; no event. A group turn's `question_ids` (the
        questions it took) are stamped with this turn, in the same transaction - only those of
        THIS group still unanswered (a question put back and taken by a later turn is
        re-stamped with that turn): post_group_reply answers a question only in its turn
        (7.7.7, step 23.1). Every confirmation another turn armed is disarmed in the same
        transaction: an arming is consumed only in the turn that made it (director 602 claim 7)."""
        if audience not in ("owner", "group"):
            raise StateGraphError("invalid_request: audience is owner or group")
        if audience == "group" and not (isinstance(group, dict) and group.get("channel") in CHANNELS
                                        and isinstance(group.get("group_ref"), str) and group["group_ref"]):
            raise StateGraphError("invalid_request: a group audience names {channel, group_ref}")
        refs = [r for r in (sender_refs or []) if isinstance(r, str) and r][:10]
        ids = [i for i in (question_ids or []) if isinstance(i, str) and i][:20]
        with self.store.transaction(write=True) as conn:
            self.steward._steward(conn, project_id)
            conn.execute("INSERT INTO state_steward_turn_audience(id,turn,audience,channel,group_ref,sender_refs_json,at) "
                         "VALUES(1,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET turn=excluded.turn,"
                         "audience=excluded.audience,channel=excluded.channel,group_ref=excluded.group_ref,"
                         "sender_refs_json=excluded.sender_refs_json,at=excluded.at",
                         (str(turn), audience, group["channel"] if audience == "group" else None,
                          group["group_ref"] if audience == "group" else None, json.dumps(refs), _now().isoformat()))
            confirmations.disarm_other_turns(conn, str(turn))
            stamped = conn.execute(
                f"UPDATE state_group_messages SET turn=? WHERE message_id IN ({','.join('?' * len(ids))}) AND channel=? "
                "AND group_ref=? AND direction='in' AND accepted=1 AND answered_by IS NULL",
                (str(turn), *ids, group["channel"], group["group_ref"])).rowcount if audience == "group" and ids else 0
        return {"recorded": True, "turn": str(turn), "audience": audience,
                **({"questions_stamped": stamped} if audience == "group" else {})}

    def group_turn(self, conn, turn, code):
        """The audience record of the group turn a public-view request (a group turn's tool)
        names, or refused with `code`: the request names the turn the host recorded last
        (`turn`, the plugin's open turn) and that turn's recorded audience is a group bound now
        (7.7.8a; the family lists the same, 7.9.5). The record is one overwritten row; naming
        its turn means a stale row can serve no turn but the one it was written for (director
        477 N1): the next turn is recorded before its first step runs, so a request of that turn
        never meets the previous turn's row as its own."""
        self.steward._steward(conn)
        row = conn.execute("SELECT * FROM state_steward_turn_audience WHERE id=1").fetchone()
        if row is None or row["audience"] != "group" or self._live_group(conn, row["channel"], row["group_ref"]) is None:
            raise StateGraphError(f"{code}: this turn is not a bound group's")
        if not isinstance(turn, str) or row["turn"] != turn:
            raise StateGraphError(f"{code}: this request is not the recorded turn's")
        return row

    def turn_asker(self, conn, turn_row):
        """Who asked in this group turn, from the audience record (never from the call):
        (role, sender_ref, label) of the one sender of the turn's questions, or - a turn that
        merged several askers' questions - ('member', None, None)."""
        refs = set(json.loads(turn_row["sender_refs_json"]))
        sender = next(iter(refs)) if len(refs) == 1 else None
        account = conn.execute("SELECT sender_ref FROM state_owner_channels WHERE channel=? AND revoked_at IS NULL",
                               (turn_row["channel"],)).fetchone()
        role = "owner" if sender is not None and account is not None and account[0] == sender else "member"
        return role, sender, self._label_of(conn, turn_row["channel"], turn_row["group_ref"], sender, role)

    def _family_group(self, conn, turn):
        """The family memory's group: only from a group turn (the public-read header and the
        recorded turn, group_turn)."""
        if not self.public_view:
            raise StateGraphError("family_memory_group_turn_only: family memory is read and written in group "
                                  "turns only")
        return self.group_turn(conn, turn, "family_memory_group_turn_only")

    def note_family_memory(self, project_id, request_key, text, turn):
        text = unicodedata.normalize("NFKC", str(text)).strip()
        if not text:
            raise StateGraphError("empty_text")
        if len(text) > FAMILY_LIMITS["entry_chars"]:
            raise StateGraphError(f"entry_too_long: at most {FAMILY_LIMITS['entry_chars']} characters")
        moment = _now()
        with self.store.transaction(write=True) as conn:
            turn = self._family_group(conn, turn)
            channel, group = turn["channel"], turn["group_ref"]
            request_hash = _hash([channel, group, text])
            replay = self.steward._replay(conn, "note_family_memory", request_key, request_hash)
            if replay is not None:
                return replay
            self._retain(conn, moment)
            entries = self._count(conn, "SELECT COUNT(*) FROM state_family_memory WHERE channel=? AND group_ref=? AND "
                                  "deleted_at IS NULL", (channel, group))
            if entries >= FAMILY_LIMITS["entries"]:
                raise StateConflict("family_memory_full: ask your owner to clear some on the dashboard")
            # "Who added it" is the turn's asker; a turn that merged several askers' questions
            # cannot tell which of them asked to remember, so it names nobody.
            role, sender, _label = self.turn_asker(conn, turn)
            entry_id = "fam-" + secrets.token_hex(8)
            conn.execute("INSERT INTO state_family_memory(entry_id,channel,group_ref,text,added_by_role,added_by_ref,at) "
                         "VALUES(?,?,?,?,?,?,?)", (entry_id, channel, group, text, role, sender, moment.isoformat()))
            result = {"noted": True, "entry_id": entry_id,
                      "added_by": self._label_of(conn, channel, group, sender, role)}
            return self.steward._record(conn, "note_family_memory", request_key, request_hash, result)

    def create_group_reminder(self, project_id, request_key, at, text, turn):
        """Step 23.1 (design-steward 7.9.4, owner 2026-11-22 「那个群问的哪个群提醒」): a family
        member's one-time reminder to THIS group, asked for in a group turn (the steward's
        group_reminder_set). The same gate as the family memory: the public-read header and the
        recorded turn of a bound group's audience (else group_reminder_group_turn_only); the
        target group and who made it come from that record, never from the call - the turn's one
        asker (questions of several people: ambiguous_requester). The reminder itself is
        core.state_steward.create_member_reminder. No State event wakes anyone (7.7.7)."""
        if not self.public_view:
            raise StateGraphError("group_reminder_group_turn_only: a family member's reminder is made in a group turn "
                                  "only")
        with self.store.transaction(write=True) as conn:
            row = self.group_turn(conn, turn, "group_reminder_group_turn_only")
            channel, group = row["channel"], row["group_ref"]
            _role, sender, _label = self.turn_asker(conn, row)
            if sender is None:
                raise StateGraphError("ambiguous_requester: the questions of this turn come from more than one person; "
                                      "the one who wants the reminder asks again alone")
            request_hash = _hash([channel, group, sender, at, text])
            replay = self.steward._replay(conn, "create_group_reminder", request_key, request_hash)
            if replay is not None:
                return replay
            bound = self._live_group(conn, channel, group)
            result = self.steward.create_member_reminder(conn, bound, sender, at, text)
            out = self.steward._record(conn, "create_group_reminder", request_key, request_hash, result)
        self._log("member reminder created", channel, group, sender)
        self.steward._notify()
        return out

    @writer_only_read("list_family_memory")
    def list_family_memory(self, turn, project_id=None):
        with self.store.transaction() as conn:
            turn = self._family_group(conn, turn)
            key = (turn["channel"], turn["group_ref"])
            note = conn.execute("SELECT text FROM state_family_note WHERE channel=? AND group_ref=?", key).fetchone()
            entries, size = [], 0
            for entry in self._entries(conn, *key):
                size += len(entry["text"])
                if size > FAMILY_LIMITS["show_chars"]:
                    break
                entries.append({"text": entry["text"], "added_by": entry["added_by_label"], "at": entry["at"]})
        return {"family_note": note[0] if note else None, "entries": entries}

    # ---------------------------------------------------------------- the host's reads
    @writer_only_read("list_owner_groups")
    def list_owner_groups(self):
        """The steward's host: each channel's bound account and live group with its @
        prefix (the bridge's whitelist). Each group's `media_keep` is 'on' only while its
        switch is on (design/steward-group-media.md section 1; anything else stores nothing),
        with `media_notice` {phase, epoch, attempts} when the host owes it a notice;
        `media_purges` names every group, live or not, whose kept media the host still owes a
        purge receipt for, with the epoch the receipt must name - whatever its switch says (an
        on group owes one after 清空记录)."""
        with self.store.transaction() as conn:
            self.steward._steward(conn)
            accounts = {r["channel"]: r["sender_ref"] for r in conn.execute(
                "SELECT channel,sender_ref FROM state_owner_channels WHERE revoked_at IS NULL AND sender_ref IS NOT NULL")}
            groups, purges = [], []
            for r in conn.execute("SELECT * FROM state_owner_groups"):
                if r["media_purge_reason"] is not None and r["media_keep_at"]:
                    purges.append({"channel": r["channel"], "group_ref": r["group_ref"], "epoch": r["media_keep_at"]})
                if r["revoked_at"] is not None:
                    continue
                group = {"channel": r["channel"], "group_ref": r["group_ref"], "label": r["label"],
                         "mention_prefix": r["mention_prefix"], "media_keep": "on" if r["media_keep"] == "on" else "off"}
                if r["media_keep"] in ("on_pending", "off_notice"):
                    group["media_notice"] = {"phase": "on" if r["media_keep"] == "on_pending" else "off",
                                             "epoch": r["media_keep_at"], "attempts": r["media_keep_attempts"]}
                groups.append(group)
        return {"owner_refs": accounts, "groups": groups, "media_purges": purges}

    @writer_only_read("list_group_recent")
    def list_group_recent(self, channel, group_ref, limit=6):
        """The steward's host: the group's last answered questions and the replies that went
        out (a withheld reply as the sentence the group saw), oldest first - a group wake's
        `recent`, which is data. Also this group's questions that carry attachments and were
        never answered (an addressed medium), each as its own entry with the metadata that
        names it (kind, ref and, when the library knew them, mime/size/durationMs - never a
        byte or a name), in the place its time gives it among the pairs; both keep their own
        last `limit` rows. And (design/steward-group-media.md section 7, owner 2026-11-23) this
        group's kept media - files posted without calling the steward while its switch was on -
        of the last kept_hours, at most kept_recent_items whatever `limit` is, each
        {at, sender, kept: true, attachments}."""
        with self.store.transaction() as conn:
            self.steward._steward(conn)
            bound = max(1, min(int(limit), 20))
            rows = conn.execute(
                "SELECT q.at, q.rowid AS ord, q.sender_ref, q.sender_role, q.body AS q, r.body AS a "
                "FROM state_group_messages q "
                "JOIN state_group_messages r ON r.message_id=q.answered_by WHERE q.channel=? AND q.group_ref=? "
                "AND q.direction='in' ORDER BY q.at DESC, q.rowid DESC LIMIT ?",
                (channel, group_ref, bound)).fetchall()
            unanswered = conn.execute(
                "SELECT at, rowid AS ord, sender_ref, sender_role, body AS q, attachments_json "
                "FROM state_group_messages WHERE channel=? AND group_ref=? AND direction='in' AND kind='question' "
                "AND answered_by IS NULL AND attachments_json IS NOT NULL "
                "ORDER BY at DESC, rowid DESC LIMIT ?",
                (channel, group_ref, bound)).fetchall()
            # design/steward-group-media.md section 7 (owner 2026-11-23, 「一天， 标出谁发的，20件」):
            # this group's kept media of the last kept_hours, at most kept_recent_items, each with
            # who sent it - a bound of its own, apart from the caller's `limit`.
            kept = conn.execute(
                "SELECT at, rowid AS ord, sender_ref, sender_role, attachments_json FROM state_group_messages "
                "WHERE channel=? AND group_ref=? AND direction='in' AND kind='kept_media' AND at>? "
                "ORDER BY at DESC, rowid DESC LIMIT ?",
                (channel, group_ref, kept_cutoff(_now()), GROUP_LIMITS["kept_recent_items"])).fetchall()
            entries = [(r["at"], r["ord"], {"at": r["at"],
                                            "sender": self._label_of(conn, channel, group_ref, r["sender_ref"],
                                                                     r["sender_role"]),
                                            "q": r["q"], "a": r["a"]}) for r in rows]
            entries += [(r["at"], r["ord"], {"at": r["at"],
                                             "sender": self._label_of(conn, channel, group_ref, r["sender_ref"],
                                                                      r["sender_role"]),
                                             "q": r["q"], "attachments": json.loads(r["attachments_json"])})
                        for r in unanswered]
            entries += [(r["at"], r["ord"], {"at": r["at"],
                                             "sender": self._label_of(conn, channel, group_ref, r["sender_ref"],
                                                                      r["sender_role"]),
                                             "kept": True, "attachments": json.loads(r["attachments_json"] or "[]")})
                        for r in kept]
            return {"recent": [entry for _, _, entry in sorted(entries, key=lambda item: (item[0], item[1]))]}

