"""novel_chapter_neon: the graph's shape and the one-call Neon writer tool."""

import json
from pathlib import Path

import pytest
import yaml

from aitelier.tools.novel_neon import impl as neon
from aitelier.tools.apply_state.impl import apply_state

ROOT = Path(__file__).resolve().parents[2]
CFG = "novel_chapter_neon"


def _steps():
    graph = yaml.safe_load((ROOT / "configs" / f"{CFG}.yaml").read_text(encoding="utf-8"))
    return {s["id"]: s for s in graph["steps"]}


# ── the graph ────────────────────────────────────────────────────────────────

def test_prose_is_written_by_tool_steps_and_never_humanized():
    steps = _steps()
    for sid, mode in (("write", "write"), ("revise", "revise")):
        assert steps[sid]["step_type"] == "tool"
        assert steps[sid]["tool_name"] == "novel_neon"
        assert steps[sid]["tool_params"]["mode"] == mode
    assert not any(s.get("agent_config") in {"novel_writer", "novel_humanizer"}
                   for s in steps.values())


def test_each_pass_calls_neon_at_most_twice():
    """Only base_gate and causal lead into a Neon step; no reviewer loops back.
    Every further Neon call is a human reject (checkpoint_reject_to)."""
    steps = _steps()
    into_neon = {sid for sid, step in steps.items()
                 for t in step.get("transitions") or []
                 if t.get("to") in {"write", "revise"}}
    assert into_neon == {"base_gate", "causal"}
    assert [t["to"] for t in steps["causal"]["transitions"]] == ["revise"]
    assert [t["to"] for t in steps["recheck"]["transitions"]] == ["finalize"]


def test_the_base_draft_is_checked_before_anyone_reviews_it():
    """probe -> seed_check -> base_gate: a stale or misnumbered draft stops the
    run before the author reads it and before Neon is called."""
    steps = _steps()
    assert [t["to"] for t in steps["probe"]["transitions"]] == ["seed_check"]
    assert steps["seed_check"]["tool_name"] == "novel_neon"
    assert steps["seed_check"]["tool_params"]["mode"] == "check"
    assert [t["to"] for t in steps["seed_check"]["transitions"]] == ["base_gate"]
    assert {sid for sid, st in steps.items() for t in st.get("transitions") or []
            if t.get("to") == "base_gate"} == {"seed_check"}


def test_checkpoints_reject_into_neon_with_the_authors_notes():
    steps = _steps()
    assert steps["base_gate"]["checkpoint"] is True
    assert steps["base_gate"]["checkpoint_reject_to"] == "write"
    assert steps["final_gate"]["checkpoint"] is True
    assert steps["final_gate"]["checkpoint_reject_to"] == "revise"
    assert set(steps["final_gate"]["tool_params"]["from_steps"]) == {
        "revise", "recheck", "finalize", "finalize_review"}


def test_booking_reads_the_revised_prose():
    assert _steps()["apply_state"]["tool_params"]["prose_step"] == "revise"


def test_seed_is_capped_like_novel_chapter():
    graph = yaml.safe_load((ROOT / "configs" / f"{CFG}.yaml").read_text(encoding="utf-8"))
    assert graph["x-aitelier"]["seed_file"] == "director_brief.md"
    assert graph["x-aitelier"]["seed_max_chars"] == 2000


# ── the tool ─────────────────────────────────────────────────────────────────

CHAPTER = "# 第2章：门房\n\n" + "\n\n".join(f"第{i}段正文，写得很长。" * 20 for i in range(6)) + "\n"


@pytest.fixture
def ws(tmp_path):
    base = tmp_path / CFG
    (base / "probe").mkdir(parents=True)
    (base / "probe" / "novel_context.md").write_text("设定与前文", encoding="utf-8")
    (base / "_seed").mkdir()
    (base / "_seed" / "director_brief.md").write_text("底稿：他读了副驾的手机。", encoding="utf-8")
    return tmp_path


class _Calls(list):
    reply = ""


def _run(ws, mode):
    out = ws / CFG / mode
    return neon.novel_neon(mode=mode, workspace_root=str(ws), config_name=CFG,
                           out_dir=str(out)), out


@pytest.fixture
def calls(monkeypatch):
    seen = _Calls()

    def fake(model, user, *, json_mode):
        seen.append({"model": model, "user": user, "json": json_mode})
        return seen.reply, {"served_by": "gemini/gemini-4-neon", "usage": {}, "seconds": 1.0}

    monkeypatch.setattr(neon, "_call", fake)
    return seen


def test_write_is_one_call_with_the_bundle_first(ws, calls):
    calls.reply = CHAPTER
    (ws / CFG / "_feedback").mkdir()
    (ws / CFG / "_feedback" / "write.md").write_text("## 反馈轮 #1\n\n赵灵别下楼。", encoding="utf-8")
    result, out = _run(ws, "write")
    assert len(calls) == 1 and calls[0]["model"] == "neon" and not calls[0]["json"]
    prompt = calls[0]["user"]
    assert prompt.startswith("设定与前文"), "the shared prefix is what the cache can reuse"
    assert "底稿：他读了副驾的手机。" in prompt and "赵灵别下楼。" in prompt
    assert (out / "chapter_draft.md").read_text(encoding="utf-8").startswith("# 第2章")
    assert json.loads((out / "neon_call.json").read_text(encoding="utf-8"))["called"] is True
    assert result["chars"] > 1000


def test_write_refuses_a_reply_that_is_not_a_chapter(ws, calls):
    calls.reply = "抱歉，我无法完成。"
    with pytest.raises(ValueError, match="no chapter"):
        _run(ws, "write")


def _drafted(ws, issues):
    (ws / CFG / "write").mkdir()
    (ws / CFG / "write" / "chapter_draft.md").write_text(CHAPTER, encoding="utf-8")
    (ws / CFG / "causal").mkdir()
    (ws / CFG / "causal" / "causal_verdict.json").write_text(
        json.dumps({"issues": issues, "passed": not issues}, ensure_ascii=False), encoding="utf-8")


def test_revise_with_nothing_to_fix_calls_nothing(ws, calls):
    _drafted(ws, [])
    result, out = _run(ws, "revise")
    assert calls == [] and result["called"] is False
    assert (out / "chapter_final.md").read_text(encoding="utf-8").strip() == CHAPTER.strip()


def test_revise_replaces_only_the_named_paragraphs(ws, calls):
    _drafted(ws, [{"quote": "第1段", "problem": "钟点不对", "fix": "改成七点"}])
    calls.reply = json.dumps({"2": "改后的第1段。\n拆出来的一段。", "3": ""}, ensure_ascii=False)
    result, out = _run(ws, "revise")
    assert len(calls) == 1 and calls[0]["json"]
    assert "「第1段」钟点不对 改法：改成七点" in calls[0]["user"]
    assert calls[0]["user"].startswith("设定与前文")
    final = [p for p in (out / "chapter_final.md").read_text(encoding="utf-8").split("\n") if p]
    original = [p for p in CHAPTER.split("\n") if p]
    assert final[:2] == original[:2]
    assert final[2:4] == ["改后的第1段。", "拆出来的一段。"]
    assert final[4:] == original[4:]
    assert result["changed"] == ["2", "3"]


def test_revise_refuses_a_patch_for_a_paragraph_that_does_not_exist(ws, calls):
    _drafted(ws, [{"quote": "x", "problem": "y", "fix": "z"}])
    calls.reply = json.dumps({"99": "多出来的"})
    with pytest.raises(ValueError, match="do not exist"):
        _run(ws, "revise")


def test_a_rejected_round_applies_only_the_latest_author_notes(ws, calls):
    _drafted(ws, [{"quote": "旧问题", "problem": "已经改过", "fix": ""}])
    (ws / CFG / "revise").mkdir()
    (ws / CFG / "revise" / "chapter_final.md").write_text(CHAPTER, encoding="utf-8")
    (ws / CFG / "_feedback").mkdir()
    (ws / CFG / "_feedback" / "revise.md").write_text(
        "## 反馈轮 #1 · a\n\n第一轮意见\n\n## 反馈轮 #2 · b\n\n第二轮意见", encoding="utf-8")
    calls.reply = json.dumps({"1": "按作者改。"}, ensure_ascii=False)
    result, _ = _run(ws, "revise")
    prompt = calls[0]["user"]
    assert "第二轮意见" in prompt
    assert "第一轮意见" not in prompt and "旧问题" not in prompt
    assert result["source"] == "author"


# ── the stamp: a base draft names the bundle it was written from ────────────

def _manifest(ws, chapter, full):
    p = ws / CFG / "probe" / "prior_chapters.json"
    p.write_text(json.dumps({"chapter": chapter, "full_text": full}), encoding="utf-8")


def _stamp_seed(ws, chapter, full, body="底稿正文。"):
    stamp = neon.make_stamp({"chapter": chapter, "full_text": full})
    (ws / CFG / "_seed" / "director_brief.md").write_text(f"{stamp}\n{body}\n", encoding="utf-8")


def test_stamp_round_trips_and_is_stripped_from_the_draft():
    full = {"10": "c" * 12, "6": "a" * 12, "7": "b" * 12}
    stamp = neon.make_stamp({"chapter": 11, "full_text": full})
    assert stamp.index("6:") < stamp.index("7:") < stamp.index("10:")
    got, body = neon.split_stamp(f"\ufeff{stamp}\n底稿。\n")
    assert got == {"chapter": 11, "full_text": full} and body == "底稿。"
    assert neon.split_stamp(neon.make_stamp({"chapter": 1, "full_text": {}}) + "\nX") == (
        {"chapter": 1, "full_text": {}}, "X")
    assert neon.split_stamp("没有戳的底稿") == (None, "没有戳的底稿")


def test_check_passes_a_draft_from_the_same_bundle_and_calls_nothing(ws, calls):
    _manifest(ws, 3, {"1": "a" * 12, "2": "b" * 12})
    _stamp_seed(ws, 3, {"1": "a" * 12, "2": "b" * 12})
    res = neon.novel_neon(mode="check", workspace_root=str(ws), config_name=CFG,
                          out_dir=str(ws / CFG / "seed_check"))
    assert res["passed"] is True and res["chapter"] == 3 and res["full_text"] == ["1", "2"]
    assert (ws / CFG / "seed_check" / "seed_check.json").is_file()
    assert calls == []


@pytest.mark.parametrize("stamp_chapter, stamp_full, match", [
    (2, {"1": "a" * 12}, "底稿是第2章的，这次运行要写第3章"),          # a chapter was booked since
    (3, {"1": "a" * 12, "2": "x" * 12}, "第2章在底稿生成后"),           # chapter 2 was edited since
    (3, {"1": "a" * 12}, "第2章在底稿生成后"),                          # same number, missing chapter
])
def test_check_refuses_a_draft_from_another_bundle(ws, calls, stamp_chapter, stamp_full, match):
    _manifest(ws, 3, {"1": "a" * 12, "2": "b" * 12})
    _stamp_seed(ws, stamp_chapter, stamp_full)
    with pytest.raises(ValueError, match=match):
        neon.novel_neon(mode="check", workspace_root=str(ws), config_name=CFG,
                        out_dir=str(ws / CFG / "seed_check"))
    assert calls == []


def test_check_refuses_an_unstamped_draft(ws, calls):
    _manifest(ws, 1, {})
    with pytest.raises(ValueError, match="章号戳"):
        neon.novel_neon(mode="check", workspace_root=str(ws), config_name=CFG,
                        out_dir=str(ws / CFG / "seed_check"))


def test_neon_never_sees_the_stamp(ws, calls):
    _stamp_seed(ws, 2, {"1": "a" * 12}, body="底稿：他读了那份名单。")
    calls.reply = CHAPTER
    _run(ws, "write")
    prompt = calls[0]["user"]
    assert "底稿：他读了那份名单。" in prompt and "novel_base" not in prompt


def test_missing_inputs_fail_loudly(tmp_path, calls):
    with pytest.raises(ValueError, match="probe bundle"):
        neon.novel_neon(mode="write", workspace_root=str(tmp_path), config_name=CFG,
                        out_dir=str(tmp_path / "o"))


def test_a_relative_root_is_refused_before_anything_is_read(calls):
    with pytest.raises(ValueError, match="absolute"):
        neon.novel_neon(mode="write", workspace_root="ws", config_name=CFG,
                        out_dir="/tmp/o")
    assert calls == []


# ── apply_state reads the neon graph's own step dirs ─────────────────────────

def test_apply_state_looks_in_the_graph_it_was_called_from(tmp_path):
    with pytest.raises(ValueError, match=f"{CFG}/finalize/chapter_events.json"):
        apply_state(project_root=str(tmp_path), workspace_root=str(tmp_path),
                    config_name=CFG, prose_step="revise")
    fin = tmp_path / CFG / "finalize"
    fin.mkdir(parents=True)
    (fin / "chapter_events.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match=f"{CFG}/revise/chapter_final.md"):
        apply_state(project_root=str(tmp_path), workspace_root=str(tmp_path),
                    config_name=CFG, prose_step="revise")


# ── the host-side base-draft script ──────────────────────────────────────────

def _script():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "novel_base_draft", ROOT / "scripts" / "novel_base_draft.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_base_draft_prompt_is_the_task_then_the_probe_bundle_then_the_intent(tmp_path):
    from tests.unit.test_novel_tools import _seed
    repo = tmp_path / "novel"
    _seed(repo)
    prompt, manifest = _script().build_prompt(repo, "本章意图：定位园区。")
    task = (ROOT / "templates" / "novel_base_draft.md").read_text(encoding="utf-8").strip()
    assert prompt.startswith(task)
    assert prompt.index("# 材料") < prompt.index("林凡") < prompt.index("# 导演对本章的意图")
    assert prompt.rstrip().endswith("本章意图：定位园区。")
    assert manifest == {"chapter": 1, "full_text": {}}


def _book(repo, n, text=None):
    d = repo / "novel" / "chapters" / f"ch{n:04d}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "prose.md").write_text(text or f"# 第{n}章\n\n第{n}章正文。\n", encoding="utf-8")


def test_probe_fingerprints_exactly_the_chapters_it_injects_in_full(tmp_path):
    """The stamp is only as good as the manifest: it must name the chapters
    whose full text is in the bundle (the last five), not more, not fewer."""
    import re
    from tests.unit.test_novel_tools import _seed
    from aitelier.tools.state_probe.impl import state_probe
    repo = tmp_path / "novel"
    _seed(repo)
    for n in range(1, 8):
        _book(repo, n)
    out = tmp_path / "probe"
    state_probe(project_root=str(repo), out_dir=str(out))
    manifest = json.loads((out / "prior_chapters.json").read_text(encoding="utf-8"))
    bundle = (out / "novel_context.md").read_text(encoding="utf-8")
    injected = re.findall(r"(?m)^### 第(\d+)章全文$", bundle)
    assert manifest["chapter"] == 8
    assert sorted(manifest["full_text"], key=int) == injected == ["3", "4", "5", "6", "7"]


def test_a_stamped_draft_goes_stale_when_a_chapter_is_booked_or_edited(tmp_path):
    """End to end through the real probe: the draft the script stamps passes the
    run's check on the same repo, and fails once the repo moves on."""
    from tests.unit.test_novel_tools import _seed
    from aitelier.tools.state_probe.impl import state_probe
    repo = tmp_path / "novel"
    _seed(repo)
    for n in (1, 2):
        _book(repo, n)
    _, manifest = _script().build_prompt(repo, "")
    seed = _script().stamped("底稿。", manifest)

    def run_check():
        ws = tmp_path / "ws"
        state_probe(project_root=str(repo), out_dir=str(ws / CFG / "probe"))
        (ws / CFG / "_seed").mkdir(parents=True, exist_ok=True)
        (ws / CFG / "_seed" / "director_brief.md").write_text(seed, encoding="utf-8")
        return neon.novel_neon(mode="check", workspace_root=str(ws), config_name=CFG,
                               out_dir=str(ws / CFG / "seed_check"))

    assert run_check()["chapter"] == 3
    _book(repo, 2, "# 第2章\n\n改过的第2章。\n")
    with pytest.raises(ValueError, match="第2章在底稿生成后"):
        run_check()
    _book(repo, 3)
    with pytest.raises(ValueError, match="底稿是第3章的，这次运行要写第4章"):
        run_check()


def test_base_draft_seed_cap_matches_the_pipeline():
    graph = yaml.safe_load((ROOT / "configs" / f"{CFG}.yaml").read_text(encoding="utf-8"))
    assert _script().SEED_MAX_CHARS == graph["x-aitelier"]["seed_max_chars"]
