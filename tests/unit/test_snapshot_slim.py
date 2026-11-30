"""The notebooks in the driver's startup / post-compaction snapshot (snapshot-slim).

`/context` sends each notebook as `snapshot_notebook(get_driver_note answer)`: every
rule, the newest INFORMATIONAL_NEWEST informational lines, where the rest are, and
each line as `{id, line}` under one `address_prefix`. get_driver_note itself is
unchanged. On 2026-11-29 the full read answer was 98.5% of the platform director's
288,535-character snapshot, re-sent after every compaction.
"""
import json

import pytest

from core.state_commands import execute
from core.state_database import StateDatabase
from core.state_driver_index import INFORMATIONAL_NEWEST, snapshot_line, snapshot_notebook
from core.state_graph import StateGraphError
from core.state_service import StateService
from core.drivers import DriverRegistry
from tests.support import state_template

J = lambda o: len(json.dumps(o, ensure_ascii=False, separators=(",", ":")))
MARK = {"in_force": "[in force]", "informational": "[informational]"}


@pytest.fixture
def ada(tmp_path, state_db_copy):
    db = StateDatabase(state_db_copy(state_template.state_registry, tmp_path / "state.sqlite"))
    StateService(db, actor="fixture", project_read_trusted=True).create_project("alpha", "alpha")
    registry = DriverRegistry(db, "test-only-pepper-not-a-production-secret")
    registry.register("ada", "ada", actor="test")
    registry.set_membership("alpha", "ada", "member", 0, "fixture", actor="test")
    return db, StateService(db, actor="driver:ada", driver_id="ada", project_read_trusted=True)


def write(service, scope, assertion, n, **extra):
    return execute(service, "write_driver_note_entry", {**scope, "assertion": assertion, "body": f"body {n}",
                   "director_identity": "ada", **extra}, allow_write=True)


def test_the_mark_index_line_placed_goes_and_only_that_one():
    # The mark the builder placed: at the end, or before the trailing [landed: ...].
    assert snapshot_line("keep three places [in force]", "in_force") == "keep three places"
    assert snapshot_line("keep three places [in force] [landed: driver.md]", "in_force") == \
        "keep three places [landed: driver.md]"
    assert snapshot_line("an old note [informational]", "informational") == "an old note"
    # An assertion that itself ends with " [in force]" (an old writing habit, 12 lines
    # of the live aitelier project notebook on 2026-11-29): only the outer mark goes.
    assert snapshot_line("verify by the terminal list [in force] [in force]", "in_force") == \
        "verify by the terminal list [in force]"
    assert snapshot_line("verify by the list [in force] [in force] [landed: x]", "in_force") == \
        "verify by the list [in force] [landed: x]"
    # An assertion that quotes the whole landed shape keeps its text.
    quoted = 'lines read "A [in force] [landed: B]" in the index'
    assert snapshot_line(quoted + " [in force] [landed: two places]", "in_force") == \
        quoted + " [landed: two places]"
    assert snapshot_line(quoted + " [in force]", "in_force") == quoted


def test_snapshot_form_is_the_read_answer_minus_redundant_columns(ada):
    db, service = ada
    assertions = ["plain rule", "landed rule", "body ends with a mark [in force]",
                  'quotes "A [in force] [landed: B]" inside']
    for n, text in enumerate(assertions):
        write(service, {"project_id": "alpha"}, text, n, landed="driver.md" if n % 2 else "")
    note = execute(service, "get_driver_note", {"project_id": "alpha"})
    snap = snapshot_notebook(note, "note://alpha/")
    assert "index" not in snap
    assert {k: v for k, v in snap.items() if k not in ("address_prefix", "rules", "rules_chars", "informational_count")} == \
        {k: v for k, v in note.items() if k != "index"}, "every count and the revision stay as read"
    assert snap["informational_count"] == 0 and "informational_newest" not in snap and "informational_reader" not in snap
    assert len(snap["rules"]) == len(note["index"])
    for row, line in zip(note["index"], snap["rules"]):
        assert set(line) == {"id", "line"}
        assert snap["address_prefix"] + line["id"] == row["address"]
        # The delta invariant: exactly one mark fewer than the read line.
        mark = MARK[row["force"]]
        assert line["line"].count(mark) == row["index_line"].count(mark) - 1, (row, line)
    lines = [r["line"] for r in snap["rules"]]
    assert lines[1] == "landed rule [landed: driver.md]"
    assert lines[2] == "body ends with a mark [in force]"
    assert lines[3] == 'quotes "A [in force] [landed: B]" inside [landed: driver.md]'


def test_private_notebook_rules_in_full_informational_newest_by_created_at(ada, monkeypatch):
    """M2 and M3: the newest 20 by created_at, and a size bound that shape tests cannot give."""
    import core.state_driver_notes as notes
    db, service = ada
    scope = {"driver_id": "ada"}
    # created_at deliberately out of write order (and some stamps shared, so entry_id
    # breaks ties): "newest" is the highest stamp, not the last write.
    stamps = iter(f"2026-11-{1 + (n * 5) % 10:02d}T{(n * 3) % 12:02d}:00:00Z" for n in range(130))
    monkeypatch.setattr(notes, "now", lambda: next(stamps))
    written = []
    for n in range(130):
        force = "in_force" if n < 30 else "informational"
        written.append((write(service, scope, f"entry number {n:03d} of the fixture notebook", n, force=force), force))
    monkeypatch.undo()
    note = execute(service, "get_driver_note", scope)
    assert note["index_count"] == 130
    snap = snapshot_notebook(note, "dnote://ada/")
    assert len(snap["rules"]) == 30
    assert snap["informational_count"] == 100
    assert len(snap["informational_newest"]) == min(INFORMATIONAL_NEWEST, 100) == 20
    stamp = {e["entry_id"]: e["created_at"] for e, _ in written}
    assert len(set(stamp.values())) < 130 and list(stamp.values()) != sorted(stamp.values())
    informational = [e["entry_id"] for e, force in written if force == "informational"]
    newest = sorted(informational, key=lambda i: (stamp[i], i))[-20:]
    assert [r["id"] for r in snap["informational_newest"]] == newest
    for r in snap["rules"] + snap["informational_newest"]:
        assert snap["address_prefix"] + r["id"] in {row["address"] for row in note["index"]}
    assert "driver_note_index" in snap["informational_reader"] and 'force="informational"' in snap["informational_reader"]
    assert "search_driver_note_entries" in snap["informational_reader"]
    # M3, the size witness: the rendered notebook is no larger than its lines plus a
    # fixed head, and well under half of the read answer it replaces.
    by_id = {row["address"]: row for row in note["index"]}
    kept = snap["rules"] + snap["informational_newest"]
    bound = sum(J({"id": r["id"], "line": r["line"]}) + 1 for r in kept) + J(
        {k: v for k, v in snap.items() if k not in ("rules", "informational_newest")}) + 64
    assert J(snap) <= bound
    assert J(snap) <= 0.45 * J(note), (J(snap), J(note))
    assert len(by_id) == 130


def test_fewer_informational_than_the_window_are_all_listed(ada):
    _, service = ada
    for n in range(3):
        write(service, {"driver_id": "ada"}, f"note {n}", n, force="informational")
    snap = snapshot_notebook(execute(service, "get_driver_note", {"driver_id": "ada"}), "dnote://ada/")
    assert snap["rules"] == [] and snap["informational_count"] == 3
    assert len(snap["informational_newest"]) == 3
    assert "newest 3 of 3" in snap["informational_reader"]


def test_driver_note_index_force_filter_and_unchanged_default(ada):
    _, service = ada
    scope = {"driver_id": "ada"}
    for n in range(6):
        write(service, scope, f"entry {n}", n, force="in_force" if n % 3 == 0 else "informational")
    default = execute(service, "driver_note_index", scope)
    assert execute(service, "driver_note_index", {**scope, "force": None}) == default
    assert [e["force"] for e in default["entries"]] == ["in_force", "informational", "informational"] * 2
    rules = execute(service, "driver_note_index", {**scope, "force": "in_force"})
    info = execute(service, "driver_note_index", {**scope, "force": "informational"})
    assert [e["entry_id"] for e in rules["entries"]] == [e["entry_id"] for e in default["entries"] if e["force"] == "in_force"]
    assert [e["entry_id"] for e in info["entries"]] == [e["entry_id"] for e in default["entries"] if e["force"] == "informational"]
    assert info["truncated"] is False
    limited = execute(service, "driver_note_index", {**scope, "force": "informational", "limit": 2})
    assert limited["index_count"] == 2 and limited["truncated"] is True
    with pytest.raises(Exception):
        execute(service, "driver_note_index", {**scope, "force": "superseded"})
    with pytest.raises(StateGraphError, match="force must be"):
        service.driver_notes.entry_index("alpha", force="bogus")


def test_rules_chars_is_the_listed_rule_lines_and_zero_when_empty(ada):
    """rule-review: what the rules cost in every snapshot, from the same lines it lists."""
    _, service = ada
    empty = snapshot_notebook(execute(service, "get_driver_note", {"project_id": "alpha"}), "note://alpha/")
    assert empty["rules"] == [] and empty["rules_chars"] == 0
    for n, text in enumerate(["first rule", "second rule with a landing"]):
        write(service, {"project_id": "alpha"}, text, n, landed="driver.md" if n else "")
    write(service, {"driver_id": "ada"}, "an informational note", 9, force="informational")
    snap = snapshot_notebook(execute(service, "get_driver_note", {"project_id": "alpha"}), "note://alpha/")
    assert snap["rules_chars"] == sum(len(r["line"]) for r in snap["rules"]) == len("first rule") + len("second rule with a landing [landed: driver.md]")
    private = snapshot_notebook(execute(service, "get_driver_note", {"driver_id": "ada"}), "dnote://ada/")
    assert private["rules_chars"] == 0, "informational lines are not rules"
