"""A failed apply_state must leave the novel tree exactly as it was.

Live cost (novel-chapter-98264c92, chapter 5): apply_state wrote ch0005/ and
posted 林凌漆's card, then refused the second event (王超 had no bible card).
The chapter files existed, index.yaml still said 4 chapters written, and every
retry then failed DIFFERENTLY — next_chapter_number() derives from the dirs on
disk (6) while the journal declared 5. Recovery took a human with a git
checkout and rm -rf.

The tree is a git repo, so the guarantee is checkable: after a failed apply,
`git status` is clean.
"""
import re
import subprocess
from pathlib import Path

import pytest

from aitelier import novel_state as ns
from aitelier.tools.apply_state import impl as apply_state_impl
from aitelier.tools.apply_state.impl import apply_state
from aitelier.tools.state_probe.impl import state_probe

from tests.unit.test_novel_tools import (GOOD_PROSE, _seed, _write_events,
                                         _write_prose)


def _git_status(ws) -> str:
    # Scoped to novel/ — in these tests the step staging dirs land in the same
    # tmp root (in production they live in the skillflow workspace, not the repo).
    return subprocess.run(["git", "status", "--porcelain", "--", "novel"], cwd=ws,
                          capture_output=True, text=True).stdout.strip()


def _phase_one(tmp_path):
    """Seed a novel and commit it, so a refusal can be told apart from the seed
    by `git status` alone."""
    _seed(tmp_path, git=True)
    _write_prose(tmp_path, GOOD_PROSE)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=tmp_path, check=True,
                   capture_output=True)
    assert _git_status(tmp_path) == "", "seed must start from a clean tree"
    return tmp_path


def _events_of_the_live_failure():
    """Chapter 5's journal, in miniature: the protagonist books fine, then an
    on-stage-but-never-booked character is refused."""
    return {
        "chapter": 1, "title": "x", "summary": "林凡突破，王超登场。",
        "events": [
            {"entity_type": "protagonist", "entity_name": "林凡",
             "changes": {"power_level": 15}, "reason": "初战突破"},
            {"entity_type": "character", "entity_name": "王超",
             "create": False, "changes": {"status": "dead"}, "reason": "被杀"},
        ],
        "appearances": [{"name": "林凡"}],
    }


class TestAMidSequenceRefusalWritesNothing:
    @pytest.fixture
    def ws(self, tmp_path):
        _seed(tmp_path, git=True)
        _write_prose(tmp_path, GOOD_PROSE)
        _write_events(tmp_path, _events_of_the_live_failure())
        assert _git_status(tmp_path) == "", "seed must start from a clean tree"
        return tmp_path

    def test_the_refusal_still_teaches(self, ws):
        with pytest.raises(ValueError, match="还没有档案"):
            apply_state(workspace_root=str(ws))

    def test_no_chapter_dir_is_left_behind(self, ws):
        with pytest.raises(ValueError):
            apply_state(workspace_root=str(ws))
        assert not ns.chapter_dir(ws, 1).exists()
        assert ns.written_chapters(ws) == []
        assert ns.next_chapter_number(ws) == 1   # a retry books the SAME chapter

    def test_the_first_events_card_is_not_modified(self, ws):
        with pytest.raises(ValueError):
            apply_state(workspace_root=str(ws))
        card = ns.load_characters(ws)["林凡"]
        assert card["power_level"] == 10, "the earlier event must not survive"
        assert not card.get("progression")
        assert not ns.character_path(ws, "王超").exists()

    def test_the_ledger_and_the_tree_still_agree(self, ws):
        before = ns.load_yaml(ns.state_dir(ws) / "index.yaml")
        with pytest.raises(ValueError):
            apply_state(workspace_root=str(ws))
        assert ns.load_yaml(ns.state_dir(ws) / "index.yaml") == before

    def test_git_sees_no_change_at_all(self, ws):
        with pytest.raises(ValueError):
            apply_state(workspace_root=str(ws))
        assert _git_status(ws) == ""

    def test_the_corrected_retry_just_works(self, ws):
        """The recovery that needed a human: fix the flag and run again."""
        with pytest.raises(ValueError):
            apply_state(workspace_root=str(ws))
        record = _events_of_the_live_failure()
        record["events"][1]["create"] = True
        _write_events(ws, record)
        result = apply_state(workspace_root=str(ws))
        assert result["applied"] is True and result["chapter"] == 1
        assert ns.load_characters(ws)["王超"]["status"] == "dead"
        assert ns.load_yaml(ns.state_dir(ws) / "index.yaml")["chapters_written"] == 1


class TestAFailureAnywhereInTheWritePhase:
    """Validation catches the entity refusals; the transaction covers the rest
    of the sequence — the derived-state rebuild, the audit, a plain bug."""

    @pytest.fixture
    def ws(self, tmp_path):
        _seed(tmp_path, git=True)
        _write_prose(tmp_path, GOOD_PROSE)
        _write_events(tmp_path, {
            "chapter": 1, "title": "x", "summary": "林凡突破。",
            "events": [{"entity_type": "protagonist", "entity_name": "林凡",
                        "changes": {"power_level": 15}, "reason": "突破"}],
            "appearances": [{"name": "林凡"}],
            "arc_updates": [{"name": "求道长生", "nodes_completed": ["n1"]}],
        })
        return tmp_path

    def test_a_crash_after_the_events_rolls_everything_back(self, ws, monkeypatch):
        def boom(_ws):
            raise RuntimeError("index rebuild exploded")
        monkeypatch.setattr(ns, "rebuild_index", boom)

        with pytest.raises(RuntimeError, match="exploded"):
            apply_state(workspace_root=str(ws))

        assert _git_status(ws) == ""
        assert not ns.chapter_dir(ws, 1).exists()
        assert ns.load_characters(ws)["林凡"]["power_level"] == 10
        arcs = ns.load_yaml(ns.bible_dir(ws) / "arcs.yaml")
        assert arcs[0]["nodes"][0]["status"] == "pending"

    def test_a_failed_rollback_reports_both_causes(self, ws, monkeypatch):
        monkeypatch.setattr(ns, "rebuild_index",
                            lambda _ws: (_ for _ in ()).throw(RuntimeError("boom")))
        monkeypatch.setattr(ns, "_rollback",
                            lambda *a: (_ for _ in ()).throw(OSError("disk gone")))
        with pytest.raises(RuntimeError, match="ROLLBACK FAILED") as e:
            apply_state(workspace_root=str(ws))
        assert "disk gone" in str(e.value) and "boom" in str(e.value)


class TestTheProbeNamesWhoHasNoCardYet:
    """Live: 李默 and 周小雨 have been on stage since chapter 3 with no bible
    card. Nobody computes that difference, so the first chapter that books an
    event for them discovers it at apply_state — the chapter's last step."""

    def test_an_on_stage_character_without_a_card_is_listed(self, tmp_path):
        _seed(tmp_path)
        ns.dump_yaml(ns.state_dir(tmp_path) / "index.yaml",
                     {"by_character": {"林凡": [1, 2], "李默": [3, 4]}})
        pack = state_probe(workspace_root=str(tmp_path),
                           out_dir=str(tmp_path / "probe"))
        text = (tmp_path / "probe" / "novel_context.md").read_text(encoding="utf-8")
        assert pack["next_chapter"] == 1
        section = text.split("出场过但还没有档案的角色")[1].split("\n## ")[0]
        assert "李默" in section and "create: true" in section
        assert "林凡" not in section          # 林凡 has a card — not listed

    def test_nothing_is_said_when_every_name_has_a_card(self, tmp_path):
        _seed(tmp_path)
        ns.dump_yaml(ns.state_dir(tmp_path) / "index.yaml",
                     {"by_character": {"林凡": [1]}})
        state_probe(workspace_root=str(tmp_path), out_dir=str(tmp_path / "probe"))
        text = (tmp_path / "probe" / "novel_context.md").read_text(encoding="utf-8")
        assert "还没有档案的角色" not in text


class TestAnAliasIsNotANewCharacter:
    """Cards carry the forms the prose uses (郑毅 → 郑队/老郑, and the seed's
    王老 → 王长老), and appearances get logged under whichever one the chapter
    said. Everything downstream keys on the canonical name, so an alias reads as
    an unknown character — one `create: true` away from a SECOND card for
    somebody who already has one, with the balances then split across both."""

    def test_the_probe_does_not_offer_an_alias_as_cardless(self, tmp_path):
        _seed(tmp_path)
        ns.dump_yaml(ns.state_dir(tmp_path) / "index.yaml",
                     {"by_character": {"王长老": [3], "李默": [3]}})
        state_probe(workspace_root=str(tmp_path), out_dir=str(tmp_path / "probe"))
        text = (tmp_path / "probe" / "novel_context.md").read_text(encoding="utf-8")
        section = text.split("出场过但还没有档案的角色")[1].split("\n## ")[0]
        assert "李默" in section
        assert "王长老" not in section, "王长老 is 王老's alias — he has a card"

    def test_booking_under_an_alias_is_refused_with_the_real_name(self, tmp_path):
        _seed(tmp_path)
        with pytest.raises(ValueError, match="别名") as e:
            ns.validate_events(tmp_path, [
                {"entity_type": "character", "entity_name": "王长老",
                 "create": True, "changes": {"tier": 3}, "reason": "x"}])
        assert "王老" in str(e.value)          # the name to use instead

    def test_no_duplicate_card_reaches_the_bible(self, tmp_path):
        _seed(tmp_path, git=True)
        _write_prose(tmp_path, GOOD_PROSE)
        _write_events(tmp_path, {
            "chapter": 1, "title": "x", "summary": "王长老现身。",
            "events": [{"entity_type": "character", "entity_name": "王长老",
                        "create": True, "changes": {"tier": 3}, "reason": "x"}],
            "appearances": [{"name": "王长老"}]})
        with pytest.raises(ValueError, match="别名"):
            apply_state(workspace_root=str(tmp_path))
        assert not ns.character_path(tmp_path, "王长老").exists()
        assert _git_status(tmp_path) == ""

    def test_a_real_characters_own_name_is_never_shadowed(self, tmp_path):
        """Sloppy data: 赵四's card lists a real character's name as an alias.
        The real card must win — 林凡's events keep going to 林凡."""
        _seed(tmp_path)
        card = ns.load_characters(tmp_path)["赵四"]
        card["aliases"] = ["林凡"]
        ns.dump_yaml(ns.character_path(tmp_path, "赵四"), card)
        assert "林凡" not in ns.alias_owners(ns.load_characters(tmp_path))
        ns.validate_events(tmp_path, [
            {"entity_type": "character", "entity_name": "林凡",
             "changes": {"power_level": 12}, "reason": "ok"}])


class TestValidateEvents:
    def test_a_created_entity_is_known_to_later_entries(self, tmp_path):
        _seed(tmp_path)
        ns.validate_events(tmp_path, [
            {"entity_type": "character", "entity_name": "王超", "create": True,
             "changes": {"status": "alive"}, "reason": "登场"},
            {"entity_type": "character", "entity_name": "王超",
             "changes": {"power_level": 3}, "reason": "同章再记一笔"},
        ])

    def test_it_refuses_the_whole_list_for_one_bad_entry(self, tmp_path):
        _seed(tmp_path)
        with pytest.raises(ValueError, match="还没有档案"):
            ns.validate_events(tmp_path, [
                {"entity_type": "protagonist", "entity_name": "林凡",
                 "changes": {"power_level": 15}, "reason": "ok"},
                {"entity_type": "character", "entity_name": "王超",
                 "changes": {"status": "dead"}, "reason": "no card"},
            ])

    def test_an_unknown_faction_still_needs_create(self, tmp_path):
        _seed(tmp_path)
        with pytest.raises(ValueError, match="faction"):
            ns.validate_events(tmp_path, [
                {"entity_type": "faction", "entity_name": "青云门",
                 "changes": {"power": 1}, "reason": "x"}])

    def test_apply_events_alone_is_atomic_too(self, tmp_path):
        """Not only via apply_state — the balances layer refuses up front."""
        _seed(tmp_path)
        with pytest.raises(ValueError, match="还没有档案"):
            ns.apply_events(tmp_path, [
                {"entity_type": "protagonist", "entity_name": "林凡",
                 "changes": {"power_level": 15}, "reason": "ok"},
                {"entity_type": "character", "entity_name": "神秘人",
                 "changes": {"tier": 9}, "reason": "no card"},
            ], 1)
        assert ns.load_characters(tmp_path)["林凡"]["power_level"] == 10


class TestARefToSomethingThatDoesNotExistWritesNothing:
    """A journal's thread_updates / arc_updates / appearances may only name
    things that ALREADY exist (a thread may instead say `action: register`).

    An unknown name there used to be a line in apply_report.json's warnings,
    produced AFTER the chapter had been booked and committed, so the loss was
    invisible to everybody: an "unknown thread" hint never reached threads.yaml
    (the thread kept its old last_hint and got no ledger row), an "unknown arc"
    node completion never reached the arc (the frontier never advanced), and an
    alias appearance never set the card's last_appearance while the reverse
    index filed the alias as a SECOND person — the one-person-two-cards split
    validate_events already refuses for events[]. So the refusal has to happen
    where validate_events does: before the transaction opens, so a refused
    journal writes no byte at all.
    """

    def _journal(self, **refs):
        record = {"chapter": 1, "title": "x", "summary": "林凡突破。",
                  "events": [{"entity_type": "protagonist", "entity_name": "林凡",
                              "changes": {"power_level": 15}, "reason": "突破"}],
                  "appearances": [{"name": "林凡"}]}
        record.update(refs)
        return record

    def _refused(self, ws, match):
        with pytest.raises(ValueError, match=match) as e:
            apply_state(workspace_root=str(ws))
        return str(e.value)

    def _assert_nothing_written(self, ws):
        assert _git_status(ws) == "", "a refused journal must write no byte"
        assert not ns.chapter_dir(ws, 1).exists()
        assert ns.written_chapters(ws) == []
        assert ns.next_chapter_number(ws) == 1   # a retry books the SAME chapter
        # the earlier entries in the same journal must not have been posted
        assert ns.load_characters(ws)["林凡"]["power_level"] == 10

    def _scaffold(self, tmp_path):
        _seed(tmp_path, git=True)
        _write_prose(tmp_path, GOOD_PROSE)
        assert _git_status(tmp_path) == "", "seed must start from a clean tree"

    def _threads_bytes(self, ws):
        return (ns.bible_dir(ws) / "threads.yaml").read_bytes()

    def _arcs_bytes(self, ws):
        return (ns.bible_dir(ws) / "arcs.yaml").read_bytes()

    # ── threads ──

    def test_an_unknown_thread_ref_is_refused_and_teaches_register(self, tmp_path):
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal(thread_updates=[
            {"name": "改名前伏笔", "action": "hint", "detail": "提了一句"}]))
        before = self._threads_bytes(tmp_path)
        msg = self._refused(tmp_path, "thread_updates")
        assert "改名前伏笔" in msg
        assert "register" in msg                     # the legal alternative
        assert "改过名" in msg                       # the stale-canon possibility
        self._assert_nothing_written(tmp_path)
        assert self._threads_bytes(tmp_path) == before

    def test_register_is_the_legal_way_to_name_a_new_thread(self, tmp_path):
        """ONE journal, brand-new thread: register first, hint second. A name
        registered EARLIER IN THE SAME LIST counts as known — the rule
        validate_events already uses for `create: true` — so this must book,
        while a record that only hints an unknown name is refused (above)."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal(thread_updates=[
            {"name": "新伏笔", "action": "register", "detail": "铜铃发热"},
            {"name": "新伏笔", "action": "hint", "detail": "又响了一次"}]))
        result = apply_state(workspace_root=str(tmp_path))
        assert result["applied"] is True and result["chapter"] == 1
        assert not any("unknown thread" in w for w in result["warnings"])
        threads = ns.load_yaml(ns.bible_dir(tmp_path) / "threads.yaml")
        t = next(t for t in threads if t["name"] == "新伏笔")
        assert t["introduced_chapter"] == 1
        assert t["hint_count"] == 1 and t["last_hint"] == "又响了一次"

    # ── arcs ──

    def test_an_unknown_arc_ref_is_refused_and_names_the_existing_arcs(self, tmp_path):
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal(arc_updates=[
            {"name": "另一条线", "nodes_completed": ["n1"]}]))
        before = self._arcs_bytes(tmp_path)
        msg = self._refused(tmp_path, "arc_updates")
        assert "另一条线" in msg and "求道长生" in msg
        self._assert_nothing_written(tmp_path)
        assert self._arcs_bytes(tmp_path) == before

    def test_an_unknown_node_inside_a_known_arc_is_refused(self, tmp_path):
        """The other half of the same loss: the arc exists, the node does not,
        so the claimed completion vanished and the frontier never moved."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal(arc_updates=[
            {"name": "求道长生", "nodes_completed": ["n9"]}]))
        before = self._arcs_bytes(tmp_path)
        msg = self._refused(tmp_path, "arc_updates")
        assert "求道长生" in msg and "n9" in msg
        self._assert_nothing_written(tmp_path)
        assert self._arcs_bytes(tmp_path) == before
        arcs = ns.load_yaml(ns.bible_dir(tmp_path) / "arcs.yaml")
        assert all(nd["status"] == "pending" for nd in arcs[0]["nodes"])

    # ── appearances ──

    def test_an_appearance_under_an_alias_is_refused_with_the_canonical_name(
            self, tmp_path):
        """王长老 is 王老's alias (the seed's card carries it). Booking under it
        set no card's last_appearance and added a second person to the reverse
        index — a split that only shows up chapters later."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal(
            appearances=[{"name": "林凡"}, {"name": "王长老"}]))
        msg = self._refused(tmp_path, "appearances")
        assert "王长老" in msg and "王老" in msg
        self._assert_nothing_written(tmp_path)
        assert "last_appearance" not in ns.load_characters(tmp_path)["王老"]
        assert not ns.character_path(tmp_path, "王长老").exists()
        index = ns.load_yaml(ns.state_dir(tmp_path) / "index.yaml") or {}
        assert "王长老" not in (index.get("by_character") or {})

    def test_a_cardless_walk_on_still_books_with_a_warning(self, tmp_path):
        """出场不建档,记事件才建档 — no card and nobody's alias is legitimate."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal(
            appearances=[{"name": "林凡"}, {"name": "李默"}]))
        result = apply_state(workspace_root=str(tmp_path))
        assert result["applied"] is True and result["chapter"] == 1
        assert any("appearance logged for unknown character '李默'" in w
                   for w in result["warnings"])
        assert not ns.character_path(tmp_path, "李默").exists()
        index = ns.load_yaml(ns.state_dir(tmp_path) / "index.yaml") or {}
        assert (index.get("by_character") or {}).get("李默") == [1]


class TestRegisterOnlyNamesANewThread:
    """`register` is documented as the way to NAME a new thread, and the model
    reads it that way for old ones too. Both resulting shapes were measured at
    base 65f141c6 against the real functions:

      * `register` on a label already in threads.yaml passed validate_refs, booked
        no byte into threads.yaml, silently dropped the entry's description/
        importance, and warned `thread 'X': unknown action 'register'` — which
        teaches the opposite of the documentation;
      * `register` on a name differing from a registered label only by
        DECORATION — the Chinese quotes dropped, the label wrapped in markdown,
        or padded with spaces — passed validate_refs and created a SECOND thread
        {name, status: open, introduced_chapter} with ZERO warnings. That shell
        keeps the journal's own description/type/importance/earliest_reveal when
        the entry supplies them (re-measured 2026-12-02 after a reviewer found
        the refusal claiming it kept none) and has none of the real thread's
        hint history. For the padded shape the register ledger row even landed
        in the REAL thread's ledger file (safe_filename strips the padding), so
        threads.yaml and the ledger diverged.

    So both are refused before the first write, naming the registered label; a
    genuinely new name still registers, and register-then-hint inside ONE
    journal still books.
    """

    LABEL = "园区里“还有很多人”"

    def _journal(self, thread_updates):
        return {"chapter": 1, "title": "x", "summary": "林凡突破。",
                "events": [{"entity_type": "protagonist", "entity_name": "林凡",
                            "changes": {"power_level": 15}, "reason": "突破"}],
                "appearances": [{"name": "林凡"}],
                "thread_updates": thread_updates}

    def _scaffold(self, tmp_path):
        """The seed plus one registered label that carries Chinese quotes — the
        exact shape whose decoration gets lost on the way back."""
        _phase_one(tmp_path)
        threads = ns.load_yaml(ns.bible_dir(tmp_path) / "threads.yaml")
        threads.append({"name": self.LABEL, "description": "园区里的人",
                        "importance": 6})
        ns.dump_yaml(ns.bible_dir(tmp_path) / "threads.yaml", threads)
        subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True,
                       capture_output=True)
        subprocess.run(["git", "commit", "-m", "register label"], cwd=tmp_path,
                       check=True, capture_output=True)
        assert _git_status(tmp_path) == ""
        return tmp_path

    def _refused(self, ws):
        with pytest.raises(ValueError) as e:
            apply_state(workspace_root=str(ws))
        assert "thread_updates" in str(e.value)
        return str(e.value)

    def _assert_nothing_written(self, ws, threads_before):
        assert _git_status(ws) == "", "a refused journal must write no byte"
        assert not ns.chapter_dir(ws, 1).exists()
        assert ns.written_chapters(ws) == []
        assert ns.next_chapter_number(ws) == 1   # a retry books the SAME chapter
        assert ns.load_characters(ws)["林凡"]["power_level"] == 10
        assert (ns.bible_dir(ws) / "threads.yaml").read_bytes() == threads_before
        assert not (ns.ledger_dir(ws) / "threads"
                    / f"{ns.safe_filename(self.LABEL)}.jsonl").exists()

    def _threads_before(self, ws):
        return (ns.bible_dir(ws) / "threads.yaml").read_bytes()

    def test_register_on_a_registered_label_is_refused_and_teaches_the_real_actions(
            self, tmp_path):
        """The recorded failure: registered label + `register` -> the misleading
        `unknown action 'register'` warning and a dropped description."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "身世之谜", "action": "register",
             "description": "这条描述本该写进去", "importance": 9}]))
        before = self._threads_before(tmp_path)

        msg = self._refused(tmp_path)

        assert "身世之谜" in msg                     # the registered label, verbatim
        assert "已经登记" in msg
        assert "register" in msg and "新" in msg     # register only names a NEW thread
        for action in ("hint", "resolve", "abandon"):
            assert action in msg                     # what DOES act on an existing one
        assert "description" in msg and "importance" in msg
        self._assert_nothing_written(tmp_path, before)

    @pytest.mark.parametrize("variant", [
        "园区里还有很多人",                       # the Chinese quotes dropped
        "**园区里“还有很多人”**",                 # wrapped in markdown emphasis
        "  园区里“还有很多人”  ",                 # padded with spaces
        "\u3000园区里“还有很多人”\u3000",         # padded with full-width spaces
        "「园区里“还有很多人”」",                 # wrapped in corner brackets
    ], ids=["quotes-dropped", "markdown", "padded", "full-width-padded",
            "bracketed"])
    def test_a_decorated_variant_of_a_registered_label_is_refused(
            self, tmp_path, variant):
        """Measured: each of these registered a second thread with ZERO warnings,
        and for the padded shape put its register ledger row into the real
        thread's ledger file. The sentence must describe what that shell really
        is — the two truthfulness tests below pin the part a reviewer caught
        being false."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": variant, "action": "register",
             "description": "空壳的另一半", "importance": 7}]))
        before = self._threads_before(tmp_path)
        names_before = {t["name"] for t in ns.load_yaml(
            ns.bible_dir(tmp_path) / "threads.yaml")}

        msg = self._refused(tmp_path)

        assert self.LABEL in msg, "the registered label must be named verbatim"
        assert "register" in msg and "第二条伏笔" in msg
        assert "ledger" in msg                      # the divergence it would cause
        self._assert_nothing_written(tmp_path, before)
        names_after = {t["name"] for t in ns.load_yaml(
            ns.bible_dir(tmp_path) / "threads.yaml")}
        assert names_after == names_before, "no shell thread may appear"

    def test_a_variant_refusal_does_not_deny_the_fields_the_shell_would_keep(
            self, tmp_path):
        """The refusal used to say the shell would carry NO description /
        importance. Re-measured on 65f141c6: the registration branch of
        apply_thread_updates copies them off the journal entry, so that sentence
        was false whenever the entry supplied them (a non-author reviewer caught
        it). The sentence and the tolerant path must agree, and the tolerant path
        is the witness for what the sentence claims."""
        self._scaffold(tmp_path)
        shell_name = f"**{self.LABEL}**"
        supplied = {"name": shell_name, "action": "register",
                    "description": "这条描述会挂在新伏笔上", "importance": 9}
        _write_events(tmp_path, self._journal([supplied]))
        before = self._threads_before(tmp_path)

        msg = self._refused(tmp_path)

        assert "description" in msg and "importance" in msg
        assert "挂在这条新伏笔身上" in msg
        assert "没有 description" not in msg, "the claim this delivery replaced"
        self._assert_nothing_written(tmp_path, before)
        # ... and this is what registering it would really do:
        ns.apply_thread_updates(tmp_path, [supplied], 1)
        shell = next(t for t in ns.load_yaml(ns.bible_dir(tmp_path) / "threads.yaml")
                     if str(t.get("name")) == shell_name)
        assert shell["description"] == "这条描述会挂在新伏笔上"
        assert shell["importance"] == 9
        assert shell["status"] == "open" and shell["introduced_chapter"] == 1

    def test_a_variant_refusal_without_fields_promises_none(self, tmp_path):
        """The other arm: with nothing supplied the sentence must not claim a
        field would be carried."""
        self._scaffold(tmp_path)
        shell_name = f"*{self.LABEL}*"
        bare = {"name": shell_name, "action": "register"}
        _write_events(tmp_path, self._journal([bare]))

        msg = self._refused(tmp_path)

        assert "只有 name / status / introduced_chapter" in msg
        assert "挂在这条新伏笔身上" not in msg
        ns.apply_thread_updates(tmp_path, [bare], 1)
        threads = ns.load_yaml(ns.bible_dir(tmp_path) / "threads.yaml")
        shell = next(t for t in threads if str(t.get("name")) == shell_name)
        assert "description" not in shell and "importance" not in shell
        assert shell["status"] == "open" and shell["introduced_chapter"] == 1

    def test_a_genuinely_new_name_still_registers_with_its_fields(self, tmp_path):
        """The legal path stays legal: a new name registers and KEEPS
        description/importance, in threads.yaml and in its own ledger."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "铜铃的秘密", "action": "register", "description": "铜铃发热",
             "importance": 7, "type": "物品", "detail": "铜铃发热"}]))
        result = apply_state(workspace_root=str(tmp_path))
        assert result["applied"] is True and result["chapter"] == 1
        t = next(t for t in ns.load_yaml(ns.bible_dir(tmp_path) / "threads.yaml")
                 if t["name"] == "铜铃的秘密")
        assert t["description"] == "铜铃发热" and t["importance"] == 7
        assert t["introduced_chapter"] == 1 and t["status"] == "open"
        rows = ns.read_ledger(tmp_path, "threads", "铜铃的秘密")
        assert [r["type"] for r in rows] == ["register"]

    def test_register_then_hint_in_one_journal_still_books(self, tmp_path):
        """Same-journal rule validate_events uses for `create: true`: the second
        entry may name what the first one registered."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "铜铃的秘密", "action": "register", "description": "铜铃发热",
             "importance": 7},
            {"name": "铜铃的秘密", "action": "hint", "detail": "又响了一次"}]))
        result = apply_state(workspace_root=str(tmp_path))
        assert result["applied"] is True and result["chapter"] == 1
        assert not any("unknown thread" in w for w in result["warnings"])
        t = next(t for t in ns.load_yaml(ns.bible_dir(tmp_path) / "threads.yaml")
                 if t["name"] == "铜铃的秘密")
        assert t["description"] == "铜铃发热" and t["hint_count"] == 1
        assert t["last_hint"] == "又响了一次"

    def test_a_legal_register_earlier_in_the_list_does_not_shield_a_variant(
            self, tmp_path):
        """Refusal happens before ANY write, so the earlier legal entry must not
        survive either."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "铜铃的秘密", "action": "register", "description": "铜铃发热",
             "importance": 7},
            {"name": "**身世之谜**", "action": "register", "importance": 9}]))
        before = self._threads_before(tmp_path)

        msg = self._refused(tmp_path)

        assert "身世之谜" in msg
        self._assert_nothing_written(tmp_path, before)
        assert not (ns.ledger_dir(tmp_path) / "threads" / "铜铃的秘密.jsonl").exists()
        names = {t["name"] for t in ns.load_yaml(
            ns.bible_dir(tmp_path) / "threads.yaml")}
        assert "铜铃的秘密" not in names

    @pytest.mark.parametrize("action", ["hint", "resolve", "abandon"])
    def test_a_variant_action_is_told_to_use_the_label_not_about_registering(
            self, tmp_path, action):
        """Measured on the first cut of this fix: the near-miss refusal fired for
        EVERY action, so a `hint` on a decorated variant was told what
        REGISTERING it would create — the same "teaches the wrong thing" defect
        this whole check exists to remove. The refusal must be action-aware: for
        hint/resolve/abandon it says the name is a variant of the registered
        label, to use that label verbatim, and that a genuinely new thread needs
        a name that differs."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "园区里还有很多人", "action": action, "detail": "提了一句"}]))
        before = self._threads_before(tmp_path)

        msg = self._refused(tmp_path)

        assert self.LABEL in msg, "the registered label, verbatim"
        assert action in msg, "the action that cannot be booked under the variant"
        assert "装饰" in msg and "变体" in msg
        assert "空壳" not in msg, "that is what registering would create, not this"
        assert "register 只给新伏笔命名" not in msg
        assert "丢掉" in msg, "what actually happens to this update"
        self._assert_nothing_written(tmp_path, before)

    def test_a_variant_of_a_thread_registered_earlier_in_the_same_journal(
            self, tmp_path):
        """Measured on the first cut: the text said the colliding label was
        「threads.yaml 里已登记的」 — false when it was registered a few entries
        earlier in the same journal. Say which of the two it is."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "甲*", "action": "register", "description": "新线",
             "importance": 4},
            {"name": "甲", "action": "register", "importance": 9}]))
        before = self._threads_before(tmp_path)

        msg = self._refused(tmp_path)

        assert "甲*" in msg
        assert "本条日记前面" in msg
        assert "threads.yaml 里已登记的" not in msg, "it was never in threads.yaml"
        self._assert_nothing_written(tmp_path, before)
        assert ns.read_ledger(tmp_path, "threads", "甲") == []

    def test_registering_the_same_new_name_twice_in_one_journal_is_a_duplicate(
            self, tmp_path):
        """The other half of the same accuracy rule: the second `register` names
        a thread this journal created, not one threads.yaml holds."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "铜铃的秘密", "action": "register", "description": "铜铃发热"},
            {"name": "铜铃的秘密", "action": "register", "importance": 5}]))
        before = self._threads_before(tmp_path)

        msg = self._refused(tmp_path)

        assert "铜铃的秘密" in msg and "本条日记" in msg
        assert "threads.yaml 里已登记的" not in msg
        self._assert_nothing_written(tmp_path, before)

    def test_only_the_whitespace_variant_collides_with_the_registered_ledger(
            self, tmp_path):
        """The refusal above makes a concrete claim about the ledger file: the
        quotes-dropped and markdown shapes get their OWN file (safe_filename
        keeps Chinese quotes and turns `*` into `_`), while a name that differs
        only by leading/trailing whitespace collides with the registered
        thread's file. Pin the claim against the tolerant path so the sentence
        and the code cannot drift apart."""
        self._scaffold(tmp_path)
        padded = f"  {self.LABEL}  "
        marked = f"**{self.LABEL}**"

        ns.apply_thread_updates(tmp_path, [{"name": padded, "action": "register"}], 1)
        rows = ns.read_ledger(tmp_path, "threads", self.LABEL)
        assert [r["type"] for r in rows] == ["register"]
        assert rows[0]["entity"] == padded, "the row was booked under the variant name"
        assert padded in [t["name"] for t in ns.load_yaml(
            ns.bible_dir(tmp_path) / "threads.yaml")], "the shell thread is in the table"

        ns.apply_thread_updates(tmp_path, [{"name": marked, "action": "register"}], 1)
        assert len(ns.read_ledger(tmp_path, "threads", self.LABEL)) == 1, \
            "the markdown variant must NOT land in the registered thread's ledger"
        assert (ns.ledger_dir(tmp_path) / "threads"
                / f"__{self.LABEL}__.jsonl").is_file()


class TestReplayStaysTolerantForHistoricJournals:
    """replay_chapter re-books journals that were WRITTEN by older code (the
    writing bench's replay guard, the genesis ledger migration). A name that is
    unknown today was legal when the journal was archived, so replay must keep
    the warn-and-continue behaviour: the warnings are the audit trail, not a
    refusal."""

    def test_replay_chapter_still_warns_instead_of_refusing(self, tmp_path):
        _seed(tmp_path)
        threads_path = ns.bible_dir(tmp_path) / "threads.yaml"
        arcs_path = ns.bible_dir(tmp_path) / "arcs.yaml"
        before_threads, before_arcs = threads_path.read_bytes(), arcs_path.read_bytes()
        rec = {"chapter": 1, "title": "x", "summary": "旧日记",
               "events": [], "appearances": [],
               "thread_updates": [{"name": "改名前伏笔", "action": "hint",
                                   "detail": "旧名"}],
               "arc_updates": [{"name": "已删的线", "nodes_completed": ["n1"]},
                               {"name": "求道长生", "nodes_completed": ["n9"]}]}

        warnings = ns.replay_chapter(tmp_path, 1, rec)   # must not raise

        assert any("unknown thread" in w and "改名前伏笔" in w for w in warnings)
        assert any("unknown arc" in w and "已删的线" in w for w in warnings)
        assert any("unknown node" in w and "n9" in w for w in warnings)
        assert threads_path.read_bytes() == before_threads
        assert arcs_path.read_bytes() == before_arcs
        assert not (ns.ledger_dir(tmp_path) / "threads" / "改名前伏笔.jsonl").exists()

    def test_register_on_a_registered_label_warns_accurately_and_writes_nothing(
            self, tmp_path):
        """Replay must never raise, so the strict refusal cannot be reused here.
        It used to warn `thread 'X': unknown action 'register'` — which reads as
        "register is not a real action" — while writing nothing. Say the true
        thing instead, and keep threads.yaml and that thread's ledger untouched."""
        _seed(tmp_path)
        threads_path = ns.bible_dir(tmp_path) / "threads.yaml"
        before_threads = threads_path.read_bytes()
        rec = {"chapter": 1, "title": "x", "summary": "旧日记", "events": [],
               "appearances": [],
               "thread_updates": [{"name": "身世之谜", "action": "register",
                                   "description": "不该覆盖", "importance": 9}]}

        warnings = ns.replay_chapter(tmp_path, 1, rec)   # must not raise

        assert any("already registered" in w and "身世之谜" in w for w in warnings)
        assert not any("unknown action" in w for w in warnings)
        assert threads_path.read_bytes() == before_threads
        assert not (ns.ledger_dir(tmp_path) / "threads" / "身世之谜.jsonl").exists()
        t = next(t for t in ns.load_yaml(threads_path) if t["name"] == "身世之谜")
        assert t["description"] == "林凡的真实身份"   # not the entry's description
        assert t["importance"] == 8                   # nor its importance


class TestArcUpdatesOnlyBooksTheKeysTheReaderReads:
    """The module docstring used to advertise arc_updates as {"name",
    milestone_completed, current_phase, status} — keys with no reader anywhere.
    A journal written from it passed validate_refs (which walks only
    nodes_completed) and then booked nothing while the chapter committed: the
    whole arc advance was dropped in silence, with zero warnings. The reader now
    warns about every key it does not read, and the docstring pins the real
    shape, so the two cannot drift apart again.
    """

    # The two names the old docstring advertised and nothing ever read. They are
    # kept out of impl.py's own text — the guard below reads the file.
    DEAD_KEYS = ("milestone_completed", "current_phase")

    def _journal(self, arc_updates):
        return {"chapter": 1, "title": "x", "summary": "林凡突破。",
                "events": [{"entity_type": "protagonist", "entity_name": "林凡",
                            "changes": {"power_level": 15}, "reason": "突破"}],
                "appearances": [{"name": "林凡"}],
                "arc_updates": arc_updates}

    def _scaffold(self, tmp_path):
        _seed(tmp_path, git=True)
        _write_prose(tmp_path, GOOD_PROSE)
        assert _git_status(tmp_path) == "", "seed must start from a clean tree"

    def test_the_old_documented_keys_warn_and_book_nothing(self, tmp_path):
        """A journal written from the old docstring is legal (validate_refs sees
        no nodes_completed to check) and therefore commits — so the warning is
        the only thing standing between the writer and a silently lost arc."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([{
            "name": "求道长生", "milestone_completed": "拜入宗门",
            "current_phase": "练气", "status": "进行中"}]))
        arcs_path = ns.bible_dir(tmp_path) / "arcs.yaml"
        before = arcs_path.read_bytes()

        result = apply_state(workspace_root=str(tmp_path))

        assert result["applied"] is True, "an unknown key must not refuse the chapter"
        for key in self.DEAD_KEYS + ("status",):
            warning = next((w for w in result["warnings"] if f"'{key}'" in w), None)
            assert warning, f"no warning names {key!r}: {result['warnings']}"
            assert "nodes_completed" in warning, \
                f"the warning for {key!r} must point at nodes_completed: {warning}"
        # Nothing was booked: no node moved, no ledger row, arcs.yaml untouched.
        assert arcs_path.read_bytes() == before
        arcs = ns.load_yaml(arcs_path)
        assert all(nd["status"] == "pending" for nd in arcs[0]["nodes"])
        assert "status" not in arcs[0] or arcs[0]["status"] != "completed"
        assert ns.read_ledger(tmp_path, "arcs", "求道长生") == []

    def test_a_proper_entry_books_the_node_without_an_unknown_key_warning(
            self, tmp_path):
        """The tolerant half: name / nodes_completed / notes are what the reader
        reads, so they must never be reported as unknown — and the completion
        must actually land (node done + ledger row)."""
        self._scaffold(tmp_path)
        _write_events(tmp_path, self._journal([
            {"name": "求道长生", "nodes_completed": ["n1"], "notes": "拜入宗门"}]))

        result = apply_state(workspace_root=str(tmp_path))

        assert result["applied"] is True
        assert not any("unknown key" in w for w in result["warnings"]), \
            result["warnings"]
        arcs = ns.load_yaml(ns.bible_dir(tmp_path) / "arcs.yaml")
        assert arcs[0]["nodes"][0]["status"] == "done"
        assert arcs[0]["nodes"][0]["completed_chapter"] == 1
        rows = ns.read_ledger(tmp_path, "arcs", "求道长生")
        assert [r["type"] for r in rows] == ["node_completed", "note"]

    def test_the_docstring_still_documents_the_shape_the_reader_reads(self):
        """Drift guard with teeth: it extracts the keys the docstring actually
        writes for arc_updates and requires them to be EXACTLY the keys the
        reader reads. A token search was not enough — re-adding the old
        "status" key, inventing a key, or dropping "notes" all left it green.

        The block spans lines and contains a nested ``[node_id, ...]``, so
        bracket-match from the first '[' after "arc_updates" instead of
        assuming one line.
        """
        source = Path(apply_state_impl.__file__).read_text(encoding="utf-8")
        assert '"arc_updates"' in source, "impl.py no longer documents arc_updates"
        open_at = source.index("[", source.index('"arc_updates"'))
        depth = 0
        block = None
        for i in range(open_at, len(source)):
            if source[i] == "[":
                depth += 1
            elif source[i] == "]":
                depth -= 1
                if depth == 0:
                    block = source[open_at:i + 1]
                    break
        assert block is not None, "unbalanced '[' in the arc_updates docstring block"
        # Only keys are quoted and followed by ':' — node_id is bare.
        documented = set(re.findall(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:', block))
        expected = set(ns.ARC_UPDATE_KEYS)
        assert documented == expected, (
            f"documented arc_updates keys: {sorted(documented)}\n"
            f"novel_state.ARC_UPDATE_KEYS: {sorted(expected)}\n"
            f"symmetric difference: {sorted(documented ^ expected)} — the "
            f"docstring the finalize agent works from has drifted from the shape "
            f"apply_arc_updates actually reads (a key with no reader books "
            f"nothing and is only warned about)")
        for dead in self.DEAD_KEYS:
            assert dead not in block, (
                f"{dead!r} has no reader (see novel_state.apply_arc_updates) but "
                f"the documented arc_updates shape still advertises it: {block}")
