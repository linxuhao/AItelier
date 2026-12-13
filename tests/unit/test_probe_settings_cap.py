"""state_probe bounds the settings material and refuses past the cap; the
earlier chapters go in whole; the prompt assembler never clips the bundle."""

import pytest

from aitelier.novel_state import bible_dir, chapter_dir
from aitelier.tools.state_probe.impl import check_settings_size, state_probe
from core.context_bounds import BOUNDED_UPSTREAM_MARKER, is_bounded_upstream
from core.prompt_assembler import MAX_CONTEXT_LINES, PromptAssembler
from tests.unit.test_novel_tools import _seed


def _book(repo, n, lines):
    d = chapter_dir(repo, n)
    d.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"第{n}章第{i}段。" for i in range(lines))
    (d / "prose.md").write_text(f"# 第{n}章\n\n{body}\n", encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "novel"
    _seed(r)
    return r


def test_long_chapters_are_injected_whole_and_never_count_against_the_cap(repo, tmp_path):
    """Five chapters far past both the line budget and the character cap: the
    probe passes, and every line of every chapter is in the bundle."""
    for n in range(1, 6):
        _book(repo, n, 3000)
    out = tmp_path / "probe"
    state_probe(project_root=str(repo), out_dir=str(out), settings_max_chars=60000)
    bundle = (out / "novel_context.md").read_text(encoding="utf-8")
    assert len(bundle) > 60000 and len(bundle.splitlines()) > MAX_CONTEXT_LINES
    for n in range(1, 6):
        assert f"第{n}章第2999段。" in bundle


def test_settings_past_the_cap_fail_the_step_before_anything_is_written(repo, tmp_path):
    (bible_dir(repo) / "author-feedback.md").write_text(
        "## §9 一批很长的裁定\n\n" + "这是一条硬约束。" * 9000, encoding="utf-8")
    out = tmp_path / "probe"
    with pytest.raises(ValueError, match=r"超过上限 60000 字.*§9 一批很长的裁定"):
        state_probe(project_root=str(repo), out_dir=str(out), settings_max_chars=60000)
    assert not (out / "novel_context.md").exists()


def test_the_cap_is_on_characters_and_inclusive():
    check_settings_size("字" * 100, 100)
    with pytest.raises(ValueError, match="101 字，超过上限 100 字"):
        check_settings_size("# 标题\n" + "字" * 96, 100)


def test_the_bundle_is_marked_bounded_and_the_assembler_passes_it_whole(repo, tmp_path):
    for n in range(1, 4):
        _book(repo, n, 1000)
    out = tmp_path / "probe"
    state_probe(project_root=str(repo), out_dir=str(out))
    bundle = (out / "novel_context.md").read_text(encoding="utf-8")
    assert bundle.splitlines()[0] == BOUNDED_UPSTREAM_MARKER
    entry = "### FILE: novel_context.md\n" + bundle      # how a step entry arrives
    assert len(entry.splitlines()) > MAX_CONTEXT_LINES
    assert is_bounded_upstream(entry)
    assert PromptAssembler._clip_context_entry("Step probe", entry, "causal") == entry


def test_an_unmarked_entry_is_still_clipped():
    entry = "### FILE: big.md\n" + "\n".join(f"line {i}" for i in range(MAX_CONTEXT_LINES + 50))
    clipped = PromptAssembler._clip_context_entry("Step other", entry, "x")
    assert clipped != entry and "上下文截断" in clipped
    late = "### FILE: big.md\n" + "\n" * 10 + BOUNDED_UPSTREAM_MARKER + "\n" + entry
    assert not is_bounded_upstream(late), "the marker counts only at the top of the entry"
