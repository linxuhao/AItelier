"""SQLite binding for the versioned director-messaging contract."""
from __future__ import annotations

from copy import deepcopy
from functools import partial, wraps
from datetime import datetime, timezone
import json
import re
import sqlite3
import unicodedata
from uuid import UUID, uuid4

from core.director_messaging_protocol import DirectorMessageError, SCHEMA_ID, V3_SCHEMA_ID, ERROR_CODES
from core.message_secret_guard import refuse_credential_values
from core.drivers import recipient_presence_block
from core.state_driver_notes import _redact
from core.state_privacy import UntrustedDatabase, writer_only_read
from core.state_schema_migration import add_column_if_missing


def _message_errors(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except DirectorMessageError as exc:
            # Capability/quorum semantics do not widen the negotiated wire.
            # Every refusal exposed to a legacy caller must fit its closed enum.
            code = exc.code
            if self.reply_schema == SCHEMA_ID and code not in ERROR_CODES:
                code = "invalid_request"
            raise DirectorMessageError(code, self.reply_schema,
                                       message=exc.envelope["detail"]["message"] if code == exc.code else None) from exc
    return invoke


SCHEMA = """
CREATE TABLE IF NOT EXISTS state_director_messages (
    message_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    sender_project_id TEXT NOT NULL,
    director_identity TEXT NOT NULL,
    actor TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    reply_to_delivery_id TEXT,
    delivery_mode TEXT NOT NULL DEFAULT 'transient'
        CHECK(delivery_mode IN ('transient','standing')),
    FOREIGN KEY(sender_project_id) REFERENCES state_projects(project_id)
);
CREATE TABLE IF NOT EXISTS state_director_deliveries (
    delivery_id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL,
    target_project_id TEXT NOT NULL,
    delivery_seq INTEGER NOT NULL CHECK(delivery_seq > 0),
    status TEXT NOT NULL CHECK(status IN ('unread','acknowledged','resolved')),
    version INTEGER NOT NULL CHECK(version > 0),
    UNIQUE(message_id,target_project_id),
    UNIQUE(target_project_id,delivery_seq),
    FOREIGN KEY(message_id) REFERENCES state_director_messages(message_id),
    FOREIGN KEY(target_project_id) REFERENCES state_projects(project_id)
);
CREATE INDEX IF NOT EXISTS state_director_deliveries_inbox
ON state_director_deliveries(target_project_id,delivery_seq);
CREATE TABLE IF NOT EXISTS state_director_inbox_sequences (
    project_id TEXT PRIMARY KEY,
    next_seq INTEGER NOT NULL CHECK(next_seq > 0),
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
CREATE TABLE IF NOT EXISTS state_director_idempotency (
    actor TEXT NOT NULL,
    scope_project_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    request_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY(actor,scope_project_id,operation,request_key),
    FOREIGN KEY(scope_project_id) REFERENCES state_projects(project_id)
);
"""


def _invalid(message=None):
    raise DirectorMessageError("invalid_request", message=message)


def _db_id(value, field=None):
    if not isinstance(value, str) or not 1 <= len(unicodedata.normalize("NFC", value)) <= 320:
        _invalid(f"{field}: must be text of 1 to 320 characters" if field else None)
    return value


def _nfc(value, minimum, maximum, field=None):
    if not isinstance(value, str):
        _invalid(f"{field}: must be text" if field else None)
    value = unicodedata.normalize("NFC", value)
    if not minimum <= len(value) <= maximum:
        _invalid(f"{field}: must contain {minimum} to {maximum} characters after NFC normalization" if field else None)
    return value


def _integer(value, minimum, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        _invalid()
    return value


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _success(result):
    return {"schema": SCHEMA_ID, "result": result}


def _row_message(row):
    return {key: row[key] for key in (
        "message_id", "thread_id", "sender_project_id", "director_identity", "actor",
        "subject", "body", "created_at", "reply_to_delivery_id", "delivery_mode")}


def _row_delivery(row):
    return {key: row[key] for key in (
        "delivery_id", "message_id", "target_project_id", "delivery_seq", "status", "version")}


_MESSAGES_TABLE = "state_director_messages"


def _messages_has_reply_fk(conn) -> bool:
    """Whether ``state_director_messages`` still carries the inline FK that made a
    reply to a driver-inbox delivery impossible (see ``_drop_reply_fk``)."""
    return any(row["table"] == "state_director_deliveries" and row["from"] == "reply_to_delivery_id"
               for row in conn.execute(f"PRAGMA foreign_key_list({_MESSAGES_TABLE})"))


def _drop_reply_fk(conn) -> None:
    """Rebuild ``state_director_messages`` without the reply FK, keeping every row.

    Only runs while the FK is present, and re-reads it inside the caller's
    ``BEGIN IMMEDIATE`` so a concurrent opener that already rebuilt the table is
    a no-op. Every column of the live table is carried over by name (the copy is
    refused on any missing column), the row count is compared, and every index
    and trigger on the table is recreated verbatim from sqlite_master.
    """
    if not _messages_has_reply_fk(conn):
        return
    before = [row["name"] for row in conn.execute(f"PRAGMA table_info({_MESSAGES_TABLE})")]
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                       (_MESSAGES_TABLE,)).fetchone()[0]
    scratch = _MESSAGES_TABLE + "_rebuild"
    # Take the live DDL and strip only the reply FK clause: the rest of the
    # table (columns, CHECKs, the sender FK, defaults) is preserved as written.
    body = ddl[ddl.index("(") + 1:ddl.rindex(")")]
    columns_part, constraints_part = [], []
    for part in _split_top_level(body):
        # Compare with ALL whitespace removed: the stored text reads
        # "FOREIGN KEY(x)", and removing spaces turns that into "FOREIGNKEY(x)".
        squashed = re.sub(r"\s+", "", part).upper()
        if squashed.startswith("FOREIGNKEY(REPLY_TO_DELIVERY_ID)"):
            continue
        # ALTER TABLE ADD COLUMN can leave a column after table constraints in the
        # stored text; a column may not follow a constraint, so reorder.
        if squashed.startswith(("FOREIGNKEY", "PRIMARYKEY", "UNIQUE", "CHECK", "CONSTRAINT")):
            constraints_part.append(part.strip())
        else:
            columns_part.append(part.strip())
    scratch_ddl = f"CREATE TABLE {scratch} ({', '.join(columns_part + constraints_part)})"
    custom = conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') "
                          "AND sql IS NOT NULL", (_MESSAGES_TABLE,)).fetchall()
    conn.execute(scratch_ddl)
    columns = ",".join('"' + name + '"' for name in before)
    conn.execute(f"INSERT INTO {scratch}({columns}) SELECT {columns} FROM {_MESSAGES_TABLE}")
    old_count = conn.execute(f"SELECT COUNT(*) FROM {_MESSAGES_TABLE}").fetchone()[0]
    new_count = conn.execute(f"SELECT COUNT(*) FROM {scratch}").fetchone()[0]
    if old_count != new_count:
        raise sqlite3.IntegrityError(f"{_MESSAGES_TABLE} migration count mismatch")
    conn.execute(f"DROP TABLE {_MESSAGES_TABLE}")
    conn.execute(f"ALTER TABLE {scratch} RENAME TO {_MESSAGES_TABLE}")
    for row in custom:
        conn.execute(row[0])


def _split_top_level(body: str):
    """Split a CREATE TABLE column/constraint list on commas outside parentheses."""
    depth, start = 0, 0
    for index, char in enumerate(body):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            yield body[start:index]
            start = index + 1
    yield body[start:]


def _migrate_reply_fk(db) -> None:
    """Drop the reply FK from an existing database, once, under BEGIN IMMEDIATE."""
    with db.get_connection() as conn:
        if not _messages_has_reply_fk(conn):
            return
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _drop_reply_fk(conn)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
        conn.execute("PRAGMA foreign_keys=ON")


def initialize(db) -> None:
    """Create the mailbox tables on a real handle (the leaf's own, or the one
    an untrusted store runs ``initialize_state_schema`` on before dropping it)."""
    with db.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        columns = {row["name"] for row in conn.execute(
            "PRAGMA table_info(state_director_messages)")}
        add_column_if_missing(conn, "state_director_messages", "delivery_mode",
                              "TEXT NOT NULL DEFAULT 'transient' "
                              "CHECK(delivery_mode IN ('transient','standing'))")
        from core import director_messaging_quorum as quorum
        # Decided from the snapshot taken before any ADD, as before: the legacy
        # ack backfill below runs exactly when this call found ack_mode missing.
        migrate_acks = "ack_mode" not in columns
        for name, definition in [
            ("sender_driver_id", "TEXT"),
            ("ack_mode", "TEXT NOT NULL DEFAULT 'at_least_n' CHECK(ack_mode IN ('at_least_n','broadcast'))"),
            ("ack_quorum", "INTEGER NOT NULL DEFAULT 1 CHECK(ack_quorum>=1)"),
            # Step 24.1c (design-steward 7.8.10a): the owner message a steward's handoff
            # cites, checked when written; never part of a reply (the contract's message
            # shape is unchanged).
            ("cites_owner_message_id", "TEXT"),
        ]:
            add_column_if_missing(conn, "state_director_messages", name, definition)
        conn.executescript(quorum.SCHEMA)
        if migrate_acks:
            conn.execute("INSERT OR IGNORE INTO state_director_legacy_acks SELECT delivery_id FROM state_director_deliveries WHERE status IN ('acknowledged','resolved')")
        conn.commit()
    # Runs on its own connection after the one above has closed: the rebuild takes
    # BEGIN IMMEDIATE and must not overlap an open transaction on this handle.
    _migrate_reply_fk(db)


# The reader's own page ceiling: ``list_director_messages`` accepts limit 1..100.
_NEWEST_PAGE = 100


def _newest_rows(read, slice_size: int = 8):
    """The NEWEST ``slice_size`` rows of a forward-paged read, in ascending order.

    ``read(after=, limit=)`` is ``list_director_messages``, which pages FORWARD
    from a delivery cursor, so its first page holds the OLDEST matching rows. A
    newest-first selection therefore has to reach the END of the matching
    stream: draining the pages is what makes that possible without widening the
    reader's contract (``after``/``next_after``/``has_more`` keep meaning
    exactly what they meant). Only the tail is retained, so memory stays bounded
    by ``slice_size`` however long the inbox is.

    Returns ``(rows, matched_total)``. The total comes from the FIRST page, where
    the cursor is 0, so it counts every matched row - the same number a one-shot
    read reports, and the number the resume projections turn into their
    ``omitted`` counts.
    """
    kept, matched_total, after = [], 0, 0
    while True:
        result = read(after=after, limit=_NEWEST_PAGE)["result"]
        if after == 0:
            matched_total = result["matched_total"]
        kept = (kept + result["items"])[-slice_size:]
        next_after = result["next_after"]
        # A page that produced nothing (or a cursor that did not move) cannot be
        # paged past; stopping there returns the newest rows actually reached
        # instead of spinning.
        if not result["has_more"] or not result["items"] or next_after <= after:
            return kept, matched_total
        after = next_after


class SQLiteDirectorMessaging:
    """Actor-bound provider sharing State's SQLite transaction/event boundary."""

    def __init__(self, store, actor: str, *, clock=None, id_factory=None, redactor=_redact,
                 project_read_trusted: bool = False, driver_id=None):
        if not isinstance(actor, str) or not actor:
            raise ValueError("actor must be authenticated nonempty text")
        self.store = store
        self.actor = actor
        self.driver_id = driver_id
        self.v3 = bool(driver_id or actor.startswith("owner:"))
        self.reply_schema = SCHEMA_ID
        # Undeclared is UNTRUSTED: a provider rebuilt from an anonymous service's
        # store must not read the director inbox by staying silent.
        self.project_read_trusted = bool(project_read_trusted)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._id_factory = id_factory or (lambda: str(uuid4()))
        self._redactor = redactor
        if not isinstance(store.db, UntrustedDatabase):
            # Once per process per database file (core.state_schema_setup).
            from core.state_schema_setup import once
            once(store.db, "director_messaging", initialize, store.db)

    def for_actor(self, actor):
        return type(self)(self.store, actor, clock=self._clock,
                          id_factory=self._id_factory, redactor=self._redactor,
                          project_read_trusted=self.project_read_trusted,
                          driver_id=self.driver_id if actor == self.actor else None)

    def _new_id(self):
        value = self._id_factory()
        try:
            parsed = UUID(value)
        except (AttributeError, TypeError, ValueError) as exc:
            raise RuntimeError("id_factory must return a UUIDv4 string") from exc
        if parsed.version != 4 or str(parsed) != value:
            raise RuntimeError("id_factory must return a lowercase canonical UUIDv4 string")
        return value

    def _now(self):
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise RuntimeError("clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    @staticmethod
    def _project(conn, project_id):
        if conn.execute("SELECT 1 FROM state_projects WHERE project_id=?", (project_id,)).fetchone() is None:
            raise DirectorMessageError("unknown_project")

    def _cited_driver_delivery(self, conn, delivery_id):
        """The driver-inbox delivery ``delivery_id`` when it is addressed to THIS
        driver, else None. Matches the calling driver only, so a delivery to any
        other driver, or an id in no inbox, stays unknown to this caller."""
        if not self.driver_id:
            return None
        return conn.execute(
            "SELECT m.project_id,m.thread_id FROM driver_inbox_deliveries d "
            "JOIN driver_inbox_messages m ON m.message_id=d.message_id "
            "WHERE d.delivery_id=? AND d.target_driver_id=?",
            (delivery_id, self.driver_id)).fetchone()

    def _check_cited_owner_message(self, conn, sender_project_id, message_id):
        """Step 24.1c (design-steward 7.8.10a "source"): `cites_owner_message_id` is the
        steward's alone (its handoff names the owner message it passes on), and must be a
        message the owner wrote in the steward's own conversation. Anyone else, or any
        other message, is refused before a row is written."""
        from core.state_steward import steward_project
        home = steward_project()
        role = None
        if self.driver_id:
            row = conn.execute("SELECT capabilities_json FROM drivers WHERE driver_id=? AND status='active'",
                               (self.driver_id,)).fetchone()
            try:
                role = (json.loads(row[0]) or {}).get("role") if row is not None else None
            except (ValueError, TypeError, AttributeError):
                role = None
        if role != "steward" or sender_project_id != home:
            raise DirectorMessageError("invalid_request", self.reply_schema,
                                       message="cites_owner_message_id: only the steward's own letters cite an owner message")
        cited = conn.execute("SELECT project_id,sender_driver_id,channel FROM driver_inbox_messages WHERE message_id=?",
                             (message_id,)).fetchone()
        if cited is None or cited["project_id"] != home or cited["sender_driver_id"] is not None \
                or cited["channel"] != "user":
            raise DirectorMessageError("invalid_request", self.reply_schema,
                                       message="cites_owner_message_id: not_an_owner_message - name a message the "
                                               "owner wrote to the steward")

    def _dedupe(self, conn, scope, operation, request_key, payload_json):
        row = conn.execute(
            "SELECT payload_json,result_json FROM state_director_idempotency "
            "WHERE actor=? AND scope_project_id=? AND operation=? AND request_key=?",
            (self.actor, scope, operation, request_key)).fetchone()
        if row is None:
            return None
        recorded_payload = row["payload_json"]
        # A v1 send record predates the default-expanded delivery mode.  Treat
        # that exact legacy payload as the same transient request while leaving
        # the durable audit row untouched.
        if recorded_payload != payload_json and operation == "send_director_message":
            legacy = json.loads(recorded_payload)
            current = json.loads(payload_json)
            if "delivery_mode" not in legacy and current.get("delivery_mode") == "transient":
                legacy["delivery_mode"] = "transient"
                recorded_payload = _canonical(legacy)
        if recorded_payload != payload_json:
            raise DirectorMessageError("idempotency_conflict")
        result = json.loads(row["result_json"])
        if operation == "send_director_message":
            result.get("message", {}).setdefault("delivery_mode", "transient")
        result["replayed"] = True
        return self._success(result)

    def _record(self, conn, scope, operation, request_key, payload_json, result):
        conn.execute(
            "INSERT INTO state_director_idempotency"
            "(actor,scope_project_id,operation,request_key,payload_json,result_json) VALUES(?,?,?,?,?,?)",
            (self.actor, scope, operation, request_key, payload_json, _canonical(result)))
        return self._success(deepcopy(result))

    def _set_reply_schema(self, protocol_version, extended=False):
        if protocol_version not in ("v2","v3"):
            _invalid("protocol_version: must be v2 or v3")
        self.reply_schema = V3_SCHEMA_ID if protocol_version=="v3" or extended else SCHEMA_ID
        if protocol_version=="v3" or extended:
            self.v3 = True

    def _success(self, result):
        result = deepcopy(result)
        if self.reply_schema == SCHEMA_ID:
            if "message" in result:
                result["message"] = {k:v for k,v in result["message"].items()
                                     if k not in ("sender_driver_id","ack_mode","ack_quorum")}
            if "items" in result:
                result["items"] = [{"message":{k:v for k,v in i["message"].items()
                                    if k not in ("sender_driver_id","ack_mode","ack_quorum")},
                                   "delivery":i["delivery"]} for i in result["items"]]
            if "delivery" in result:
                result = {k:v for k,v in result.items() if k in ("delivery","replayed")}
        return {"schema": self.reply_schema, "result": result}

    def _acker(self, conn, project_id):
        from core.director_messaging_quorum import members
        if self.actor.startswith("owner:"):
            return "owner"
        if not self.driver_id or self.driver_id not in members(conn, project_id):
            raise DirectorMessageError("unauthorized", V3_SCHEMA_ID,
                                       message="project membership: requires an active registered member driver or owner")
        row = conn.execute("SELECT status FROM drivers WHERE driver_id=?", (self.driver_id,)).fetchone()
        if row is None or row["status"] != "active":
            raise DirectorMessageError("unauthorized", V3_SCHEMA_ID,
                                       message="project membership: requires an active registered member driver or owner")
        return self.driver_id

    @staticmethod
    def _next_delivery_seq(conn, project_id):
        row = conn.execute(
            "SELECT next_seq FROM state_director_inbox_sequences WHERE project_id=?",
            (project_id,)).fetchone()
        if row is None:
            seq = 1
            conn.execute("INSERT INTO state_director_inbox_sequences VALUES(?,?)", (project_id, 2))
        else:
            seq = row["next_seq"]
            conn.execute("UPDATE state_director_inbox_sequences SET next_seq=? WHERE project_id=?",
                         (seq + 1, project_id))
        return seq

    @_message_errors
    def send_director_message(self, sender_project_id, director_identity, request_key,
                              subject, body, target_project_id=None, broadcast=False,
                              reply_to_delivery_id=None, delivery_mode="transient",
                              ack_mode=None, ack_quorum=None, protocol_version="v2",
                              cites_owner_message_id=None):
        self._set_reply_schema(protocol_version, ack_mode is not None or ack_quorum is not None)
        if ack_mode is not None or ack_quorum is not None:
            self.v3 = True
        sender_project_id = _db_id(sender_project_id, "sender_project_id")
        director_identity = _nfc(director_identity, 1, 320, "director_identity")
        request_key = _nfc(request_key, 1, 320, "request_key")
        subject = _nfc(subject, 1, 200, "subject")
        body = _nfc(body, 0, 8000, "body")
        if type(broadcast) is not bool:
            _invalid()
        if target_project_id is not None:
            target_project_id = _db_id(target_project_id, "target_project_id")
        if reply_to_delivery_id is not None:
            reply_to_delivery_id = _db_id(reply_to_delivery_id, "reply_to_delivery_id")
        if delivery_mode not in ("transient", "standing"):
            _invalid()
        targeted = not broadcast and target_project_id is not None and reply_to_delivery_id is None
        broadcasting = broadcast and target_project_id is None and reply_to_delivery_id is None
        replying = not broadcast and target_project_id is None and reply_to_delivery_id is not None
        if sum((targeted, broadcasting, replying)) != 1:
            _invalid("target_project_id / broadcast / reply_to_delivery_id: choose exactly one destination; replies omit target_project_id")
        if targeted and target_project_id == sender_project_id:
            if self.reply_schema == V3_SCHEMA_ID:
                raise DirectorMessageError("use_driver_inbox", V3_SCHEMA_ID)
            _invalid()
        # The one credential guard for the project mailbox. Before any row is
        # written, so a refused write leaves no message and no delivery behind,
        # and it receives BOTH text fields the row keeps: subject and body.
        refuse_credential_values((subject, body), lambda detail: DirectorMessageError(
            "invalid_request", self.reply_schema, message=detail))
        payload = {
            "body": body, "broadcast": broadcast, "director_identity": director_identity,
            "reply_to_delivery_id": reply_to_delivery_id, "request_key": request_key,
            "sender_project_id": sender_project_id, "subject": subject,
            "target_project_id": target_project_id, "delivery_mode": delivery_mode,
        }
        if ack_mode is not None or ack_quorum is not None:
            self.v3 = True
            payload.update(ack_mode=ack_mode or "at_least_n", ack_quorum=ack_quorum if ack_quorum is not None else 1)
        ack_mode = "at_least_n" if ack_mode is None else ack_mode
        ack_quorum = 1 if ack_quorum is None else ack_quorum
        if ack_mode not in ("at_least_n","broadcast") or type(ack_quorum) is not int or ack_quorum<1:
            _invalid()
        if cites_owner_message_id is not None:
            # Only when given: a send without it keeps its idempotency payload as before.
            payload["cites_owner_message_id"] = _db_id(cites_owner_message_id, "cites_owner_message_id")
        payload_json = _canonical(payload)
        operation = "send_director_message"
        with self.store.transaction(write=True) as conn:
            replay = self._dedupe(conn, sender_project_id, operation, request_key, payload_json)
            if replay is not None:
                return replay
            self._project(conn, sender_project_id)
            if cites_owner_message_id is not None:
                self._check_cited_owner_message(conn, sender_project_id, cites_owner_message_id)
            thread_id = None
            if targeted:
                self._project(conn, target_project_id)
                targets = [target_project_id]
            elif broadcasting:
                targets = [row["project_id"] for row in conn.execute(
                    "SELECT project_id FROM state_projects WHERE project_id<>? ORDER BY project_id",
                    (sender_project_id,))]
                if not targets:
                    raise DirectorMessageError("no_recipients")
                if len(targets) > 200:
                    raise DirectorMessageError("recipient_limit")
            else:
                cited = conn.execute(
                    "SELECT d.target_project_id,m.sender_project_id,m.thread_id "
                    "FROM state_director_deliveries d JOIN state_director_messages m ON m.message_id=d.message_id "
                    "WHERE d.delivery_id=?", (reply_to_delivery_id,)).fetchone()
                if cited is not None:
                    if cited["target_project_id"] != sender_project_id:
                        raise DirectorMessageError("unknown_delivery")
                    self._project(conn, cited["sender_project_id"])
                    targets = [cited["sender_project_id"]]
                    thread_id = cited["thread_id"]
                else:
                    # A delivery in the CALLING driver's own driver inbox. Only that
                    # addressee may cite it: an id addressed to another driver, or
                    # in no inbox, is still unknown_delivery, so the selector does
                    # not widen. Replies go to the cited message's project.
                    cited = self._cited_driver_delivery(conn, reply_to_delivery_id)
                    if cited is None:
                        raise DirectorMessageError("unknown_delivery")
                    if cited["project_id"] is None:
                        raise DirectorMessageError(
                            "invalid_request", self.reply_schema,
                            message="reply_to_delivery_id: the cited driver-inbox message names no "
                                    "project to reply to; answer it with send_driver_message")
                    self._project(conn, cited["project_id"])
                    targets = [cited["project_id"]]
                    thread_id = cited["thread_id"]
                if targets[0] == sender_project_id:
                    # The cited letter's own project is the CALLER's project, so the
                    # reply would be delivered back into the caller's own inbox: a
                    # self-addressed message reported as success. The `targeted`
                    # branch refuses the same shape; refuse it here BEFORE any row is
                    # written, and name the channel that does answer such a letter.
                    refusal = ("reply_to_delivery_id: the cited message belongs to this same "
                               "project, so the reply would be delivered back to its sender; "
                               "answer it with send_driver_message")
                    if self.reply_schema == V3_SCHEMA_ID:
                        raise DirectorMessageError("use_driver_inbox", V3_SCHEMA_ID,
                                                   message=refusal)
                    _invalid(refusal)

            from core.director_messaging_quorum import members
            if self.v3 and ack_mode == "at_least_n" and any(ack_quorum > len(members(conn,t)) for t in targets):
                if self.reply_schema != V3_SCHEMA_ID:
                    # A v2 reply is a closed enum that does not declare
                    # ack_quorum_unreachable: constructing that code for a v2
                    # schema would only be rewritten by _message_errors into a
                    # message-less invalid_request. Refuse with a code the v2
                    # enum does declare, naming the State project that cannot
                    # satisfy the quorum and what would make it deliverable.
                    # Never a value from subject/body: the project id is an
                    # identifier the caller already named, not caller content.
                    counts = [(t, len(members(conn, t))) for t in sorted(targets)]
                    blocked = [(t, held) for t, held in counts if ack_quorum > held]
                    project, held = blocked[0]
                    also = (f" and {len(blocked) - 1} more target project(s)"
                            if len(blocked) > 1 else "")
                    raise DirectorMessageError(
                        "no_recipients", SCHEMA_ID,
                        message=(f"target project {project}{also} has {held} registered member "
                                 f"driver(s), fewer than ack_quorum={ack_quorum}: delivery under "
                                 "at_least_n needs that many member drivers registered in the "
                                 "target project, or send with ack_mode=broadcast"))
                raise DirectorMessageError("ack_quorum_unreachable", V3_SCHEMA_ID)
            message_id = self._new_id()
            thread_id = thread_id or message_id
            created_at = self._now()
            message = {
                "message_id": message_id, "thread_id": thread_id,
                "sender_project_id": sender_project_id, "director_identity": director_identity,
                "actor": self.actor, "subject": subject, "body": body,
                "created_at": created_at, "reply_to_delivery_id": reply_to_delivery_id,
                "delivery_mode": delivery_mode,
            }
            summary = self._redactor(subject + "\n" + body)[:320]
            conn.execute(
                "INSERT INTO state_director_messages"
                "(message_id,thread_id,sender_project_id,director_identity,actor,subject,body,"
                "created_at,reply_to_delivery_id,delivery_mode) VALUES(?,?,?,?,?,?,?,?,?,?)",
                tuple(message[key] for key in (
                    "message_id", "thread_id", "sender_project_id", "director_identity", "actor",
                    "subject", "body", "created_at", "reply_to_delivery_id", "delivery_mode")))
            conn.execute("UPDATE state_director_messages SET sender_driver_id=?,ack_mode=?,ack_quorum=?,"
                         "cites_owner_message_id=? WHERE message_id=?",
                         (self.driver_id,ack_mode,ack_quorum,cites_owner_message_id,message_id))
            deliveries = []
            for target in targets:
                delivery = {
                    "delivery_id": self._new_id(), "message_id": message_id,
                    "target_project_id": target,
                    "delivery_seq": self._next_delivery_seq(conn, target),
                    "status": "unread", "version": 1,
                }
                conn.execute("INSERT INTO state_director_deliveries VALUES(?,?,?,?,?,?)",
                             tuple(delivery.values()))
                if self.v3 and ack_mode == "broadcast":
                    for member in members(conn,target):
                        conn.execute("INSERT INTO state_director_delivery_acks(delivery_id,driver_id,required) VALUES(?,?,1)", (delivery["delivery_id"],member))
                self.store._event(conn, target, None, "director_message_received", {
                    "message_id": message_id, "thread_id": thread_id,
                    "delivery_id": delivery["delivery_id"], "summary": summary})
                deliveries.append(delivery)
            if self.v3:
                message.update(sender_driver_id=self.driver_id,ack_mode=ack_mode,ack_quorum=ack_quorum)
            result = {"message": message, "deliveries": deliveries, "replayed": False}
            return self._presence(conn, self._record(conn, sender_project_id, operation, request_key, payload_json, result))

    def _presence(self, conn, response):
        """Add ``recipient_presence`` / ``advice`` AFTER the idempotent record was
        written (never stored; a replay returns the record unchanged). The target
        of a project mailbox is its member drivers, minus the sender; a project
        with no registered member resolves no recipient and adds nothing. Only the
        v3 response schema declares these optional fields."""
        if self.reply_schema != V3_SCHEMA_ID:   # v2 is a frozen closed schema
            return response
        result = response["result"]
        projects = sorted({d["target_project_id"] for d in result.get("deliveries", ())})
        if not projects:
            return response
        from core.director_messaging_quorum import members
        drivers = {m for project in projects for m in members(conn, project)} - {self.driver_id}
        extra = recipient_presence_block(conn, drivers, self._clock(), fan_out=True,
                                         where="the project mailbox")
        return {**response, "result": {**result, **extra}} if extra else response

    @writer_only_read("list_director_messages")
    @_message_errors
    def list_director_messages(self, project_id, after=0, limit=100,
                               delivery_mode=None, statuses=None, needs_my_ack=False, protocol_version="v2", ack_mode=None):
        self._set_reply_schema(protocol_version, needs_my_ack or ack_mode is not None)
        if ack_mode not in (None,"at_least_n","broadcast"):
            _invalid()
        project_id = _db_id(project_id)
        after = _integer(after, 0)
        limit = _integer(limit, 1, 100)
        if delivery_mode is not None and delivery_mode not in ("transient", "standing"):
            _invalid()
        if statuses is not None:
            if (not isinstance(statuses, list) or not statuses
                    or any(not isinstance(status, str) for status in statuses)
                    or len(set(statuses)) != len(statuses)
                    or any(status not in ("unread", "acknowledged", "resolved")
                           for status in statuses)):
                _invalid()
        with self.store.transaction() as conn:
            self._project(conn, project_id)
            high = conn.execute(
                "SELECT COALESCE(MAX(delivery_seq),0) AS high "
                "FROM state_director_deliveries WHERE target_project_id=?",
                (project_id,)).fetchone()["high"]
            clauses = ["d.target_project_id=?", "d.delivery_seq>?", "d.delivery_seq<=?"]
            parameters = [project_id, after, high]
            if ack_mode is not None:
                clauses.append("m.ack_mode=?")
                parameters.append(ack_mode)
            if delivery_mode is not None:
                clauses.append("m.delivery_mode=?")
                parameters.append(delivery_mode)
            if statuses is not None:
                clauses.append("d.status IN (" + ",".join("?" for _ in statuses) + ")")
                parameters.extend(statuses)
            if needs_my_ack:
                self._acker(conn, project_id)
                if not self.v3:
                    raise DirectorMessageError("unauthorized")
                clauses.append("NOT EXISTS(SELECT 1 FROM state_director_legacy_acks l WHERE l.delivery_id=d.delivery_id)")
                clauses.append("d.status<>'resolved' AND NOT EXISTS(SELECT 1 FROM state_director_delivery_acks a WHERE a.delivery_id=d.delivery_id AND a.driver_id=? AND a.acked_at IS NOT NULL)")
                parameters.append(self.driver_id or "owner")
                clauses.append("(m.ack_mode='at_least_n' AND (SELECT COUNT(*) FROM state_director_delivery_acks a WHERE a.delivery_id=d.delivery_id AND a.acked_at IS NOT NULL)<m.ack_quorum OR m.ack_mode='broadcast' AND EXISTS(SELECT 1 FROM state_director_delivery_acks a WHERE a.delivery_id=d.delivery_id AND a.driver_id=? AND a.required=1 AND a.removed_at IS NULL AND a.acked_at IS NULL))")
                parameters.append(self.driver_id or "owner")
            where = " AND ".join(clauses)
            matched_total = conn.execute(
                "SELECT COUNT(*) AS count FROM state_director_deliveries d "
                "JOIN state_director_messages m ON m.message_id=d.message_id WHERE " + where,
                tuple(parameters)).fetchone()["count"]
            rows = conn.execute(
                "SELECT m.*,d.delivery_id,d.target_project_id,d.delivery_seq,d.status,d.version "
                "FROM state_director_deliveries d JOIN state_director_messages m ON m.message_id=d.message_id "
                "WHERE " + where + " ORDER BY d.delivery_seq LIMIT ?",
                (*parameters, limit)).fetchall()
            items = [{"message": _row_message(row), "delivery": _row_delivery(row)} for row in rows]
            if self.v3:
                from core.director_messaging_quorum import details
                for item in items:
                    item.update(details(conn,item["delivery"],self.driver_id or ("owner" if self.actor.startswith("owner:") else None)))
                    sender = conn.execute("SELECT sender_driver_id FROM state_director_messages WHERE message_id=?", (item["message"]["message_id"],)).fetchone()[0]
                    item["message"].update(sender_driver_id=sender,ack_mode=item["ack_mode"],ack_quorum=item["ack_quorum"])
            if needs_my_ack:
                items = [i for i in items if not i.get("acked_by_me") and i["delivery"]["status"]!="resolved"
                         and (i.get("ack_mode")=="broadcast" and self.driver_id in i.get("pending_drivers",[])
                              or i.get("ack_mode")=="at_least_n" and not i.get("quorum_met"))]
            has_more = matched_total > len(items)
            next_after = (items[-1]["delivery"]["delivery_seq"] if has_more
                          else max(after, high))
            return self._success({"project_id": project_id, "items": items,
                             "matched_total": matched_total, "has_more": has_more,
                             "next_after": next_after})

    def project_active_standing(self, project_id):
        """Return bounded, redacted active standing guidance without mutation.

        This is a RESUME projection - the bounded view a host renders for a
        driver that just lost its context - so it carries what the driver has
        not worked under yet: each slice is drained to its NEWEST rows (the
        reader pages forward, so only draining reaches them), the union keeps
        the newest eight, and the 3000-character budget gives way at the OLD
        end, leaving a suffix of that newest slice. Keeping the oldest rows here
        meant the newest standing guidance never reached a resuming driver.

        The public projection is unchanged apart from being truthful about what
        it leaves out: every row keeps the same JSON keys, and
        ``[omitted_active_standing=N]`` still counts matched rows the projection
        did not carry - now counted over the WHOLE broadcast set instead of the
        first page of it.
        """
        standing, matched_total = _newest_rows(partial(
            self.list_director_messages, project_id, delivery_mode="standing",
            statuses=["unread", "acknowledged"],
            protocol_version="v3" if self.v3 else "v2"))
        items = standing
        if self.v3:
            # `ack_mode="broadcast"` narrows the read to the deliveries this
            # projection can show, so matched_total counts that whole set rather
            # than a page of it (the Python filter this replaces dropped the
            # at_least_n rows the reader returned alongside them).
            transient, transient_total = _newest_rows(partial(
                self.list_director_messages, project_id, delivery_mode="transient",
                ack_mode="broadcast", protocol_version="v3",
                statuses=["unread", "acknowledged"], needs_my_ack=True))
            items = sorted(standing + transient,
                           key=lambda i: i["delivery"]["delivery_seq"])[-8:]
            matched_total += transient_total
        lines = []
        for item in items:
            message, delivery = item["message"], item["delivery"]
            lines.append(json.dumps({
                "message_id": message["message_id"],
                "thread_id": message["thread_id"],
                "delivery_id": delivery["delivery_id"],
                "sender_project_id": message["sender_project_id"],
                "delivery_seq": delivery["delivery_seq"],
                "status": delivery["status"],
                "version": delivery["version"],
                "subject": self._redactor(message["subject"]),
                "body_excerpt": self._redactor(message["body"])[:320],
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        # The lines are in ascending delivery order, so the budget has to give
        # way at the FRONT of them: the newest row is the last one dropped.
        available = len(lines)
        included = available
        while True:
            omitted = matched_total - included
            parts = lines[available - included:]
            if omitted:
                parts.append(f"[omitted_active_standing={omitted}]")
            projection = "\n".join(parts)
            if len(projection) <= 3000:
                return projection
            included -= 1

    @_message_errors
    def acknowledge_director_message(self, project_id, delivery_id, expected_version, request_key, protocol_version="v2"):
        self._set_reply_schema(protocol_version)
        return self._transition("acknowledge_director_message", project_id, delivery_id,
                                expected_version, request_key, "acknowledged")

    @_message_errors
    def resolve_director_message(self, project_id, delivery_id, expected_version, request_key, protocol_version="v2"):
        self._set_reply_schema(protocol_version)
        return self._transition("resolve_director_message", project_id, delivery_id,
                                expected_version, request_key, "resolved")

    def _transition(self, operation, project_id, delivery_id, expected_version,
                    request_key, target_status):
        project_id = _db_id(project_id)
        delivery_id = _db_id(delivery_id)
        expected_version = _integer(expected_version, 1)
        request_key = _nfc(request_key, 1, 320)
        payload_json = _canonical({
            "delivery_id": delivery_id, "expected_version": expected_version,
            "project_id": project_id, "request_key": request_key})
        with self.store.transaction(write=True) as conn:
            replay = self._dedupe(conn, project_id, operation, request_key, payload_json)
            if replay is not None:
                return replay
            self._project(conn, project_id)
            row = conn.execute("SELECT * FROM state_director_deliveries WHERE delivery_id=?",
                               (delivery_id,)).fetchone()
            if row is None or row["target_project_id"] != project_id:
                if self._cited_driver_delivery(conn, delivery_id) is None:
                    raise DirectorMessageError("unknown_delivery")
                # The delivery is addressed to THIS driver's private inbox, not to
                # this project's mailbox. The hint names the two operations that
                # settle it, and that they take no project_id. A delivery in any
                # other inbox (or none) stays indistinguishable from an unknown id.
                raise DirectorMessageError(
                    "unknown_delivery", message=(
                        "unknown_delivery: this delivery_id is in your private driver inbox; "
                        "acknowledge it with acknowledge_driver_message or resolve it with "
                        "resolve_driver_message(delivery_id, expected_version, request_key) "
                        "WITHOUT project_id (the message's project_id is context only)"))
            delivery = _row_delivery(row)
            if self.v3:
                from core.director_messaging_quorum import details
                acker = self._acker(conn, project_id)
                prior = conn.execute("SELECT acked_at FROM state_director_delivery_acks WHERE delivery_id=? AND driver_id=?", (delivery_id,acker)).fetchone()
                if target_status == "acknowledged" and prior and prior["acked_at"]:
                    original = conn.execute("SELECT result_json FROM state_director_idempotency WHERE actor=? AND scope_project_id=? AND operation=? AND json_extract(payload_json,'$.delivery_id')=? ORDER BY rowid LIMIT 1",
                                            (self.actor,project_id,operation,delivery_id)).fetchone()
                    result = json.loads(original["result_json"]) if original else {"delivery":delivery}
                    result["replayed"] = True
                    return self._success(result)
                if delivery["version"] != expected_version:
                    raise DirectorMessageError("version_conflict", V3_SCHEMA_ID)
                if delivery["status"] == "resolved":
                    if target_status == "resolved":
                        return self._record(conn,project_id,operation,request_key,payload_json,{"delivery":delivery,"replayed":False,**details(conn,delivery,acker)})
                    raise DirectorMessageError("invalid_transition", V3_SCHEMA_ID)
                if target_status == "acknowledged":
                    conn.execute("INSERT INTO state_director_delivery_acks(delivery_id,driver_id,required,acked_at) VALUES(?,?,0,?) ON CONFLICT(delivery_id,driver_id) DO UPDATE SET acked_at=excluded.acked_at",
                                 (delivery_id,acker,self._now()))
                    meta = details(conn,delivery,acker)
                    mode = conn.execute("SELECT delivery_mode FROM state_director_messages WHERE message_id=?", (delivery["message_id"],)).fetchone()[0]
                    status = "resolved" if meta["quorum_met"] and mode=="transient" else "acknowledged"
                else:
                    status = "resolved"
                conn.execute("UPDATE state_director_deliveries SET status=?,version=version+1 WHERE delivery_id=? AND version=?", (status,delivery_id,expected_version))
                delivery.update(status=status,version=expected_version+1)
                self.store._event(conn,project_id,None,"director_message_acked" if target_status=="acknowledged" else "director_message_resolved",
                                  {"delivery_id":delivery_id,"driver_id":acker,"actor":self.actor,"acks":details(conn,delivery,acker)["acks"]})
                if target_status == "acknowledged":
                    seq=conn.execute("SELECT MAX(seq) FROM state_events").fetchone()[0]
                    conn.execute("UPDATE state_director_delivery_acks SET ack_event_seq=? WHERE delivery_id=? AND driver_id=?", (seq,delivery_id,acker))
                return self._record(conn,project_id,operation,request_key,payload_json,
                                    {"delivery":delivery,"replayed":False,**details(conn,delivery,acker)})
            if delivery["status"] == target_status:
                return self._record(conn, project_id, operation, request_key, payload_json,
                                    {"delivery": delivery, "replayed": False})
            legal_source = "unread" if target_status == "acknowledged" else "acknowledged"
            if delivery["status"] != legal_source:
                raise DirectorMessageError("invalid_transition")
            if delivery["version"] != expected_version:
                raise DirectorMessageError("version_conflict")
            cursor = conn.execute(
                "UPDATE state_director_deliveries SET status=?,version=version+1 "
                "WHERE delivery_id=? AND target_project_id=? AND version=?",
                (target_status, delivery_id, project_id, expected_version))
            if cursor.rowcount != 1:
                raise DirectorMessageError("version_conflict")
            delivery["status"] = target_status
            delivery["version"] += 1
            return self._record(conn, project_id, operation, request_key, payload_json,
                                {"delivery": delivery, "replayed": False})
