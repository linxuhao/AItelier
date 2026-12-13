"""state_probe — head-of-loop tool for novel_chapter.

Two jobs, both deterministic:
1. Guard + route: fail loud if the bible is missing (novel_init not run);
   compute the next unwritten chapter number.
2. Assemble the writing context into ``novel_context.md`` (its step output),
   which the outline/draft/finalize agents read via a ``{step: probe}`` context
   source. This bridges the code repo (where the novel tree lives, for git +
   download) into the prompt — skillflow's native ``{from: workspace}`` /
   ``{from: repository}`` context sources read the skillflow workspace, NOT the
   code repo, so a tool must carry the bible across. No LLM, no mention-based
   selection: the whole (small) bible goes in; semantic relevance is the agent's
   job, and scaling to a huge cast is a future RAG concern, not this tool's.
"""

import hashlib
import json
import re
from pathlib import Path

import yaml

from aitelier import novel_state as ns
from core.context_bounds import BOUNDED_UPSTREAM_MARKER

# The settings material (everything but the earlier chapters' full text), in
# characters. 2026-12-13: 46,442 for 《灵气复苏，任侠》 at chapter 3, growing
# with every batch of author rulings.
SETTINGS_MAX_CHARS = 60000

ENDING_CHARS = 800  # 上章结尾节选长度（文风衔接用）
# bible 里由作者/导演手写的规则文档（可缺省）：原文整份进包。
RULE_DOCS = (("canon.md", "## 设定正典（canon，硬约束）"),
             ("author-feedback.md", "## 作者裁定记录（硬约束；同一事项以最新一条为准）"),
             ("style.md", "## 作者文风手册（写稿与润色必须执行）"))


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def _yaml_block(data) -> str:
    return "```yaml\n" + yaml.safe_dump(
        data, allow_unicode=True, sort_keys=False).strip() + "\n```"


# Fields kept for an off-stage dead character: they cannot speak or act, so
# the rest of the card is ledger material (look it up when a flashback needs it).
DEAD_CARD_FIELDS = ("name", "role", "status", "aliases", "last_appearance")
VOICE_CAST_RECENT = 3   # 近 N 章出场的角色 + 主角 → 声音表


def is_dead(card: dict) -> bool:
    st = str(card.get("status") or "").strip().lower()
    return st == "dead" or st.startswith(("死亡", "已死", "阵亡"))


def character_context(base: str | Path, *, compact_dead: bool = False,
                      drop_voice: frozenset | set = frozenset()) -> list[dict]:
    """CURRENT STATE ONLY + initial deltas; shared by both writing workflows.
    Ledger history (and legacy in-card ``progression``) never enters here."""
    cards = []
    for name, value in sorted(ns.load_characters(base).items()):
        c = dict(value)
        c.pop("progression", None)       # legacy (pre-ledger) cards
        if compact_dead and is_dead(c):
            cards.append({k: c[k] for k in DEAD_CARD_FIELDS if k in c})
            continue
        if name in drop_voice:
            c.pop("voice", None)         # already shown in the voice table
        initial = c.pop("initial", None)
        if initial:
            delta = {k: v for k, v in initial.items()
                     if k not in ("initial", "progression", "voice")
                     and c.get(k) != v}
            if delta:
                c["初始状态（登场时；仅列与现状不同的字段）"] = delta
        cards.append(c)
    return cards


def voice_cast(base, characters: dict[str, dict]) -> list[str]:
    """Who probably speaks this chapter: the protagonist + everyone alive who
    appeared in the last VOICE_CAST_RECENT chapters (probe runs before the
    outline, so the outline's cast is not known yet)."""
    done = ns.written_chapters(base)
    recent = set(done[-VOICE_CAST_RECENT:])
    names: list[str] = []
    for name, card in characters.items():
        if is_dead(card) or not isinstance(card.get("voice"), dict):
            continue
        last = card.get("last_appearance")
        if card.get("is_protagonist") or card.get("role") == "protagonist" \
                or (isinstance(last, int) and last in recent) \
                or (not done and card.get("voice")):
            names.append(name)
    return sorted(names)


def voice_table(characters: dict[str, dict], names: list[str]) -> list[dict]:
    return [{"name": nm, **(characters[nm].get("voice") or {})} for nm in names]


def state_probe(*, project_root: str = "", workspace_root: str = "",
                out_dir: str = "", recent_summaries: int = 3,
                recent_full: int = 5,
                thread_horizon: int = 12,
                settings_max_chars: int = SETTINGS_MAX_CHARS, **kwargs) -> dict:
    base = project_root or workspace_root or "."
    if not ns.bible_exists(base):
        raise ValueError(
            "state_probe: 该项目没有小说 bible（novel/bible/overview.md 缺失）。"
            "请先对本项目运行 novel_init 完成世界设定初始化，再写章节。")

    n = ns.next_chapter_number(base)
    bib = ns.bible_dir(base)

    # ── Assemble the context bundle (whole bible + rolling recap + last ending) ──
    parts: list[str] = [BOUNDED_UPSTREAM_MARKER,
                        f"# 第{n}章 创作上下文（自动装配，来自 bible 真相源）", ""]

    overview = _read(bib / "overview.md")
    if overview.strip():
        parts += ["## 总纲", "", overview.strip(), ""]
    compass = _read(bib / "compass.md")
    if compass.strip():
        parts += ["## 指南针（终局方向与活跃长线，不可违背）", "", compass.strip(), ""]

    for fname, title in RULE_DOCS:
        doc = _read(bib / fname)
        if doc.strip():
            parts += [title, "", doc.strip(), ""]

    world = ns.load_yaml(bib / "world.yaml", {}) or {}
    if world:
        # Two-point view (期初余额→现在): full histories (setting_log, faction
        # progression) stay in the repo for on-demand reads — the prompt gets
        # each mutated setting's trajectory endpoints, which compress the whole
        # timeline into one line (初始 0% → 现在 0.3% tells the arc).
        w = {k: v for k, v in world.items() if k != "setting_log"}  # legacy
        for f in (w.get("factions") or {}).values():
            if isinstance(f, dict):
                f.pop("progression", None)                            # legacy
        for entry in (w.get("settings") or {}).values():
            if isinstance(entry, dict):
                init = entry.pop("initial", None)
                if init:
                    delta = {k: v for k, v in init.items()
                             if entry.get(k) != v}
                    if delta:
                        entry["初始状态（与现状不同的字段）"] = delta
        parts += ["## 世界设定（当前状态，含 初始→现在；逐章演变史在 novel/ledger/"
                  "settings|factions/，用 ledger_query 按需查）", "", _yaml_block(w), ""]
    pacing = ns.load_yaml(bib / "pacing.yaml", {}) or {}
    style = ns.load_style(base)
    if style:
        pacing = {k: v for k, v in pacing.items() if k != "style"}
        parts += ["## 本书文风约束（叙述口癖黑名单与上限；continuity_check 机检）",
                  "", _yaml_block(style), ""]
    if pacing:
        parts += ["## 节奏与爽点约定", "", _yaml_block(pacing), ""]

    characters = ns.load_characters(base)
    if characters:
        # Whole cast as trajectory ENDPOINTS: current balances + an 初始 diff
        # (first-appearance state, fields that changed since). Two points draw
        # the growth line without the O(chapters) progression history — that
        # stays in the per-card file for on-demand reads.
        # Voice table FIRST, so dialogue rules are not buried under balances.
        cast = voice_cast(base, characters)
        if cast:
            parts += ["## 本章出场角色 voice（近%d章出场角色+主角；写对话逐条对照："
                      "rhythm/口头禅上限/banned_words/称呼/情绪变化。章纲新增的角色"
                      "看其角色卡的 voice）" % VOICE_CAST_RECENT, "",
                      _yaml_block(voice_table(characters, cast)), ""]
        cards = character_context(base, compact_dead=True, drop_voice=set(cast))
        parts += ["## 角色卡（当前状态 + 登场时初始状态；已死亡角色只列身份与状态。"
                  "出场角色仅限于此，新增角色须在章纲阶段提案。逐章履历在 "
                  "novel/ledger/characters/<名>.jsonl，用 ledger_query 按需查）",
                  "", _yaml_block(cards), ""]

    # 出场过、但从没记过事件 → 还没有档案。这一名单存在于反向索引与角色卡之差，
    # 谁也不会主动去算；不说出来，第一次给他们记分录时 apply_state 才拒绝，
    # 而那已经是本章的最后一步了（live: 王超 ch3 出场、ch5 才记事件）。
    # 别名不是无档案：appearances 常按正文的称呼写（郑队/老郑），把别名报成"还没
    # 建档的人"，就是在教 finalizer 给同一个人再建一张卡。
    index = ns.load_yaml(ns.state_dir(base) / "index.yaml", {}) or {}
    aliases = ns.alias_owners(characters)
    cardless = sorted(nm for nm in (index.get("by_character") or {})
                      if nm not in characters and nm not in aliases)
    if cardless:
        parts += ["## 出场过但还没有档案的角色（首次记事件时 `create: true`）", "",
                  "、".join(cardless)
                  + "——他们只是在 appearances 里出现过（出场不建档，记事件才建档）。"
                    "本章若给其中谁记 events 分录，该条必须写 `create: true`，"
                    "否则 apply_state 拒绝入册。", ""]

    # ── Plot frontier (node-driven: what each arc advances next) ──
    arcs = ns.load_yaml(bib / "arcs.yaml", []) or []
    active_arcs = [a for a in arcs if a.get("status", "active") == "active"]
    if active_arcs:
        views = []
        for a in active_arcs:
            nodes = a.get("nodes") or []
            done_nodes = [nd for nd in nodes if nd.get("status") == "done"]
            frontier = ns.arc_frontier(a)
            idx = nodes.index(frontier) if frontier in nodes else len(nodes)
            views.append({
                "name": a.get("name"), "arc_type": a.get("arc_type"),
                "description": a.get("description"),
                "最近完成": [{"id": nd.get("id"), "beat": nd.get("beat"),
                             "chapter": nd.get("completed_chapter")}
                            for nd in done_nodes[-2:]],
                "当前推进节点(frontier)": ({"id": frontier.get("id"),
                                          "beat": frontier.get("beat")}
                                         if frontier else "全部完成"),
                "后续节点预告": [{"id": nd.get("id"), "beat": nd.get("beat")}
                               for nd in nodes[idx + 1:idx + 3]],
            })
        parts += ["## 剧情前沿（节点驱动：本章应推进 frontier 节点；一个节点可跨多章，"
                  "完成时在记账中声明 nodes_completed）", "", _yaml_block(views), ""]

    # ── Threads: mechanically split by reveal gate ──
    threads = ns.load_yaml(bib / "threads.yaml", []) or []
    open_threads = [t for t in threads if t.get("status", "open") == "open"]
    revealable, locked = [], []
    for t in open_threads:
        (revealable if ns.thread_revealable(t, arcs) else locked).append(t)

    def _slim(t, with_stale=False):
        s = {"name": t.get("name"), "importance": t.get("importance"),
             "description": t.get("description")}
        hints = t.get("hints") or []          # legacy in-thread history
        last = t.get("last_hint_chapter") or max(
            (h.get("chapter", 0) for h in hints),
            default=t.get("introduced_chapter", 0) or 0)
        if with_stale and n - last >= thread_horizon and (t.get("importance") or 0) >= 6:
            s["⚠️陈旧"] = f"已 {n - last} 章无暗示，考虑本章埋一笔"
        if not with_stale:
            g = t.get("earliest_reveal") or {}
            s["解锁条件"] = f"{g.get('arc')}/{g.get('node')} 完成后"
        return s

    if revealable:
        parts += ["## 可回收伏笔（门控节点已完成或无门控；可揭开，也可继续埋设）",
                  "", _yaml_block([_slim(t, with_stale=True) for t in revealable]), ""]
    if locked:
        parts += ["## 未解锁伏笔（门控节点未完成——只可埋设暗示，不得揭开）", "",
                  _yaml_block([_slim(t) for t in locked]), ""]

    # Rolling recap + last chapter ending (the genuinely dynamic bits).
    done = ns.written_chapters(base)
    summaries = []
    for m in done[-max(0, int(recent_summaries)):]:
        sp = ns.chapter_dir(base, m) / "summary.md"
        if sp.is_file():
            summaries.append((m, sp.read_text(encoding="utf-8").strip()))
    if summaries:
        parts += ["## 最近章节摘要"]
        for m, s in summaries:
            parts += ["", f"### 第{m}章", s]
        parts += [""]
    digest = _read(ns.state_dir(base) / "digest.md")
    if digest.strip() and len(done) > int(recent_summaries):
        parts += ["## 前情摘要（近细远粗）", "", digest.strip(), ""]
    full = done[-int(recent_full):] if int(recent_full) > 0 else []
    # The earlier chapters go in whole and unbounded; everything else is the
    # settings material, which is measured before they are spliced in here.
    full_at, full_parts = len(parts), []
    if full:
        full_parts += [f"## 前{len(full)}章正文全文（已入册的既成事实；本章的章纲、正文与评审都必须先通读，"
                  "不得与之矛盾，也不得让角色重新「发现」里面已经知道的事）"]
        for m in full:
            prose = _read(ns.chapter_dir(base, m) / "prose.md").strip()
            full_parts += ["", f"### 第{m}章全文", "", prose]
        full_parts += [""]
    if done:
        prev = ns.chapter_dir(base, done[-1]) / "prose.md"
        if prev.is_file():
            ending = prev.read_text(encoding="utf-8").rstrip()[-ENDING_CHARS:]
            parts += ["## 上一章结尾（衔接文风与场景，正文必须自然承接）", "",
                      "```", ending, "```", ""]
    else:
        # First chapter: make the ABSENCE of a predecessor explicit, so the
        # outliner opens the story here instead of inventing an "上一章" (and
        # thereby drifting the chapter number forward on a revision reject).
        parts += [f"## 本章为第{n}章（全书开篇）", "",
                  "这是本书【第一章】——之前没有任何章节，没有上一章结尾，没有已发生的前情。"
                  f"直接从这里开场，不要承接、不要假设读者已知任何剧情。章号锁定为第{n}章。", ""]

    # On-demand ledger pointer. The bundle carries trajectory ENDPOINTS only
    # (初始→现在) — histories live in the repo, and the agents' read surface
    # includes it ({from: repository, mode: tool}). Without an explicit map,
    # agents don't go looking (empirically: they act on what's in front of
    # them), so name the entry points.
    if done:
        parts += [
            "## 记账库按需查询（本包只给状态两点，历史明细用 read/search 取）", "",
            "- **反向索引** `novel/state/index.yaml`：by_character / by_location / "
            "by_thread / by_node → 章号列表；`chapters:` 每章锚点行（人物/地点/节点/"
            "伏笔/单行摘要）。写到旧地点、久未出场的配角、历史伏笔时，先在这里定位章号。",
            "- **单章明细** `novel/chapters/chNNNN/`：`events.yaml`（该章全部状态变更"
            "分录）、`summary.md`（摘要）、`prose.md`（全文，很长；最近几章的全文已在本包里）。",
            "- **记账本（ledger，只供查询）** `novel/ledger/<kind>/<名>.jsonl`，kind ∈ "
            "characters/factions/settings/threads/arcs，每行一条逐章分录。按实体+章号查用 "
            "`ledger_query`（如 kind=characters, name=尹骁, field=右臂, chapter_from=8），"
            "或直接 read 单个实体文件。外部 driver 用 MCP `novel_ledger_query`（加 project_id）或 "
            "`GET /api/projects/<id>/novel/ledger`。bible 里的卡片只有当前状态，不含历史——"
            "不要读旧的 progression/setting_log/hints 块。",
            "- **边界**：`novel/chapters/` 只有**已入册的旧章**。**本章**的草稿/章纲/"
            "终稿是 step 输出，读它们用 `source: \"step:draft\"` 等 + 文件名本身"
            "（如 `read(path='chapter_draft.md', source='step:draft')`），"
            "不要拼 `novel/chapters/` 路径。", ""]

    check_settings_size("\n".join(parts), int(settings_max_chars))
    parts[full_at:full_at] = full_parts

    result = {"next_chapter": n, "has_previous": bool(done)}
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "novel_context.md").write_text("\n".join(parts), encoding="utf-8")
        (out / "probe.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "prior_chapters.json").write_text(
            json.dumps(prior_chapters(base, n, full), ensure_ascii=False, indent=2),
            encoding="utf-8")
    return result


def check_settings_size(settings: str, cap: int) -> None:
    """Refuse a settings bundle past its cap instead of letting a prompt clip it.

    The bundle is the bible, rulings, style manual, cards, frontier, summaries:
    every one a hard constraint for the writer and the checkers. A silent cut
    drops whichever comes last; the fix is an editorial decision about what the
    book still needs in front of every chapter, so it belongs to the author or
    director, and the error names the biggest sections to start from."""
    if len(settings) <= cap:
        return
    marks = [(m.start(), m.group(1)) for m in re.finditer(r"(?m)^(##? .+)$", settings)]
    sizes = sorted(((b - a, h) for (a, h), (b, _) in zip(marks, marks[1:] + [(len(settings), "")])),
                   reverse=True)[:8]
    biggest = "；".join(f"{h[:40]} {size} 字" for size, h in sizes)
    raise ValueError(
        f"state_probe: 设定材料 {len(settings)} 字，超过上限 {cap} 字（不含前几章正文全文）。"
        f"不截断：截掉哪一段都是丢一条硬约束。最大的几节：{biggest}。"
        "请精简 novel/bible（已不再适用的作者裁定归档、只管某一章的条目移出常驻材料、"
        "角色卡与世界设定只留当前状态），或经作者同意后调高本步骤的 settings_max_chars。")


def prior_chapters(base, chapter: int, full: list[int]) -> dict:
    """Which chapter this bundle is for, and a fingerprint of each earlier
    chapter it carries in full. Something written from one bundle (a base draft
    made outside the run) can be checked against another: a different chapter
    number, or a full-text chapter that was added or edited since, means the
    two bundles do not describe the same book."""
    return {"chapter": chapter,
            "full_text": {str(m): hashlib.sha256(
                (ns.chapter_dir(base, m) / "prose.md").read_bytes()).hexdigest()[:12]
                for m in full}}
