"""continuity_check — the CHEAP MECHANICAL gate on the humanized chapter.

Runs right AFTER humanize (draft → draft_review → humanize → HERE), and does two
mechanical jobs; anything needing reading comprehension (OOC, power regressions,
timeline, hook strength) is the Red reviewer's job on the DRAFT (draft_review,
with evidence-quoting) — string-matching a dead character's NAME both misses
indirect references and false-flags legitimate mentions, so it stays out.

1. Prose floor: word count vs pacing bounds, meta markers leaking into prose,
   and a crude known-AI-ism density scan (套话 frequency — NOT semantic
   AI-detection; the real de-AI-ing is humanize itself + the human at CP#2).
2. Humanize fidelity: diff against the approved draft on invariants that need NO
   reading comprehension — title line, length GROWTH, paragraph structure.
   Length SHRINK is advisory only: de-slopping necessarily shortens, so a hard
   shrink cap deadlocks against the AI-ism gate above — see the note on
   HUMANIZE_LEN_DELTA_MAX for the reproduction.
   humanize re-emits the whole chapter with no surgical-edit constraint, so a
   deleted scene or a renamed chapter would otherwise sail past Red's sign-off
   (Red reviewed the DRAFT). Whether the CAST or the meaning survived is NOT checked
   here: that needs a reader (see the note above _para_count) — gross drift
   still shows up in the counts, and the rest is Red's + the human's at CP#2.
   The draft is the truth source and stays intact, so a violation loops back to
   humanize to re-polish from it.

Returns {"passed": bool, "error": <summary>} — `passed` drives the graph
transition (fail → back to humanize, feedback injected); the full report (hard
violations + advisories) is written for downstream context.

RAISES when it cannot see the draft at all: that is a broken precondition, not a
bad chapter, and the only `passed:false` edge leads to humanize — which can only
re-emit prose and would burn the loop budget before dying on "cycle limit".
"""

import json
import re
from pathlib import Path

from aitelier import novel_state as ns

# AI-ism density gate: total banned-phrase hits per 1000 chars.
BANNED_DENSITY_MAX = 3.0
# Any single banned phrase repeated more than this many times is a violation
# regardless of density (仿佛 ×7 in one chapter is slop even in a long chapter).
BANNED_SINGLE_MAX = 4

DEFAULT_MIN_CHARS = 1500
DEFAULT_MAX_CHARS = 6000

# Humanize fidelity: the polish pass promises ±10% length and an untouched
# structure. It re-emits the WHOLE chapter (create_final) with no surgical-edit
# constraint, so it can silently drift — and nothing downstream re-checks the
# substance (Red reviewed the DRAFT; the human at CP#2 won't diff line by line).
# ASYMMETRIC on purpose: growth is a hard violation, shrink is only an advisory.
# Symmetric ±10% deadlocked against the AI-ism gate above, and the deadlock is
# structural rather than a bad threshold: AI slop IS padding, so the chars that
# must be deleted scale with the slop count while the budget scales with LENGTH
# — a sloppy enough draft always exceeds it. Reproduced 2026-09-13 end-to-end
# through the real humanizer:
#   round 1  slop 28 -> 7 (density 8.12 -> 2.28, PASSES the AI-ism gate),
#            paragraphs 50 -> 50, similarity 0.932 -> REJECTED at -11%
#   round 2  fed that feedback back: length restored to -0.1%, and every one
#            of the 28 slop phrases came back with it -> REJECTED at density 8.1
# max_loop is 2, so the chapter dies. This is the same shape as the ceiling
# deadlock recorded below, and it lands on the step's PRIMARY job.
# Raising the cap only relocates it; the cap has to stop being hard.
# What the shrink cap proxied for is covered by gates that do NOT fight
# de-slopping: a deleted scene moves the paragraph count, a renamed chapter
# trips the title check, and an unfinished chapter trips the length floor.
# Whether the MEANING survived was never this tool's job (see _para_count) —
# it belongs to humanize_review's A/B diff and the human at CP#2.
HUMANIZE_LEN_DELTA_MAX = 10.0    # percent
HUMANIZE_PARA_TOLERANCE = 0.15   # fraction of the draft's paragraph count


DEFAULT_REPEAT_WINDOW = 3         # 同一口癖连续 N 章（含本章）出现 → 警告
DEFAULT_CATCHPHRASE_MAX = 2       # voice.catchphrases 未写上限时的每章默认上限
NGRAM_MIN, NGRAM_MAX = 4, 8       # 自动发现跨章重复短语的长度区间
NGRAM_MIN_PER_CHAPTER = 2         # 每章都至少出现这么多次才算"惯用"
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


def _count(prose: str, rule: dict) -> int:
    if rule.get("pattern"):
        try:
            return len(re.findall(str(rule["pattern"]), prose))
        except re.error:
            return 0          # reported once by voice_checks, never crashes the gate
    return prose.count(str(rule.get("text") or "")) if rule.get("text") else 0


def _label(rule: dict) -> str:
    return str(rule.get("text") or f"/{rule.get('pattern')}/")


def _tic_rules(style: dict, characters: dict) -> list[dict]:
    """Per-book narration tics + every character's capped catchphrases."""
    rules: list[dict] = []
    for r in style.get("narration_tics") or []:
        r = {"text": r} if isinstance(r, str) else dict(r or {})
        if r.get("text") or r.get("pattern"):
            r.setdefault("max_per_chapter", 1)
            r["owner"] = "叙述"
            rules.append(r)
    for name, card in characters.items():
        voice = card.get("voice") if isinstance(card.get("voice"), dict) else {}
        for cp in voice.get("catchphrases") or []:
            cp = {"text": cp} if isinstance(cp, str) else dict(cp or {})
            if cp.get("text") or cp.get("pattern"):
                cp.setdefault("max_per_chapter", DEFAULT_CATCHPHRASE_MAX)
                cp["owner"] = name
                rules.append(cp)
    return rules


def _ngrams(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for run in _CJK_RUN.findall(text):
        for n in range(NGRAM_MIN, NGRAM_MAX + 1):
            for i in range(len(run) - n + 1):
                g = run[i:i + n]
                out[g] = out.get(g, 0) + 1
    return out


def repeated_across_chapters(texts: list[str], exclude: set[str],
                             top: int = 8) -> list[str]:
    """Phrases (4-8 CJK chars) used ≥NGRAM_MIN_PER_CHAPTER times in EVERY one
    of ``texts`` (consecutive chapters, current last) — the 「没平连用四章」
    shape, discovered without a configured list. Names/aliases excluded;
    only maximal phrases kept (a hit's substrings are dropped)."""
    if len(texts) < 2:
        return []
    names = sorted((x for x in exclude if x), key=len, reverse=True)
    common: dict[str, int] | None = None
    for t in texts:
        for x in names:                       # a name splits a run, never joins one
            t = t.replace(x, "|")
        grams = {g: c for g, c in _ngrams(t).items()
                 if c >= NGRAM_MIN_PER_CHAPTER}
        common = grams if common is None else {
            g: min(c, grams[g]) for g, c in common.items() if g in grams}
        if not common:
            return []
    hits = list(common)
    hits.sort(key=lambda g: (-len(g), -common[g]))
    kept: list[str] = []
    for g in hits:
        if not any(g in k for k in kept):
            kept.append(g)
    return sorted(kept, key=lambda g: -common[g])[:top]


def voice_checks(base, prose: str, n: int) -> tuple[list[str], list[str]]:
    """Per-book tic blacklist + catchphrase caps (violations) and the
    cross-chapter repeated-phrase warning (advisory)."""
    violations: list[str] = []
    advisories: list[str] = []
    style = ns.load_style(base)
    characters = ns.load_characters(base)
    rules = _tic_rules(style, characters)
    for r in list(rules):
        if r.get("pattern"):
            try:
                re.compile(str(r["pattern"]))
            except re.error as e:
                advisories.append(f"style 口癖正则无效，已跳过: /{r['pattern']}/ ({e})")
                rules.remove(r)
    for r in rules:
        c = _count(prose, r)
        cap = int(r.get("max_per_chapter", 1))
        if c > cap:
            who = "叙述口癖" if r["owner"] == "叙述" else f"{r['owner']} 的口头禅"
            violations.append(
                f"{who}『{_label(r)}』本章 {c} 次，超过上限 {cap} —— 换成具体动作/"
                "感知，或换个说法（上限见 bible style / 角色卡 voice.catchphrases）")

    window = int(style.get("repeat_window") or DEFAULT_REPEAT_WINDOW)
    prev = ns.written_chapters(base)
    prev = [m for m in prev if m < n][-(window - 1):] if window > 1 else []
    prev_texts = []
    for m in prev:
        pp = ns.chapter_dir(base, m) / "prose.md"
        if pp.is_file():
            prev_texts.append(pp.read_text(encoding="utf-8"))
    if len(prev_texts) == window - 1 and window > 1:
        texts = prev_texts + [prose]
        streak = [_label(r) for r in rules if all(_count(t, r) for t in texts)]
        if streak:
            advisories.append(
                f"口癖连续 {window} 章出现: {'、'.join(streak)} —— 考虑本章换掉")
        exclude = set(characters)
        for card in characters.values():
            exclude.update(str(a) for a in card.get("aliases") or [])
        auto = repeated_across_chapters(texts, exclude)
        if auto:
            advisories.append(
                f"跨章重复短语（连续 {window} 章每章≥{NGRAM_MIN_PER_CHAPTER} 次）: "
                + "、".join(auto) + " —— 可能是新长出的口癖；确属口癖就加进 "
                "bible style.narration_tics")
    return violations, advisories


def _title_line(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line.strip()
    return ""


def _para_count(text: str) -> int:
    return len([p for p in text.split("\n\n") if p.strip()])


# NOTE (deliberate omission): there is no cast check here.
#
# A "did the polish drop a character" gate can only be built out of name/alias
# string matching, and that is exactly the thing this tool's contract rules out:
# it MISSES indirect references (初稿「王老曾说过」→ 润色「师父曾说过」: the person
# was never on stage, yet the name vanished) and FALSE-FLAGS legitimate ones
# (short names collide with ordinary words), while still missing the real damage
# (name kept once, the character's whole scene polished away). Noisy AND leaky —
# and it was wired to a HARD gate that stalls the chapter and forces a re-polish.
# Whether the cast survived the polish needs reading comprehension, so it belongs
# to a reader: Red on the draft (七维「角色行为」, with evidence) and the human at
# CP#2. Gross drift is still caught below by genuinely mechanical invariants —
# a deleted scene moves the length/paragraph counts.


def continuity_check(*, project_root: str = "", workspace_root: str = "",
                     out_dir: str = "", prose_step_dir: str = "", **kwargs) -> dict:
    base = project_root or workspace_root or "."           # novel/ tree (pacing)
    stage = workspace_root or project_root or "."          # step outputs (prose)
    prose_dir = Path(prose_step_dir) if prose_step_dir \
        else Path(stage) / "novel_chapter" / "humanize"
    prose_path = prose_dir / "chapter_final.md"
    draft_path = Path(stage) / "novel_chapter" / "draft" / "chapter_draft.md"

    violations: list[str] = []
    advisories: list[str] = []
    blind = False          # 闸门够得着但看不见它该看的东西（对照 blind_builder）

    prose = prose_path.read_text(encoding="utf-8") if prose_path.is_file() else ""
    if not prose:
        violations.append(f"正文文件缺失: {prose_path}")

    n = ns.next_chapter_number(base)

    if prose:
        # ── Word count vs pacing bounds ──
        pacing = ns.load_yaml(ns.bible_dir(base) / "pacing.yaml", {}) or {}
        count = ns.char_count(prose)
        lo = int(pacing.get("min_chars_per_chapter", DEFAULT_MIN_CHARS))
        hi = int(pacing.get("max_chars_per_chapter", DEFAULT_MAX_CHARS))
        # 只卡下限，上限降为 advisory。上限本来就卡错了步骤：篇幅是 draft 定的，
        # humanize 只许改语言——而下面的「润色字数漂移 ±10%」明令它不得增删情节。
        # 两条规则合起来常常无解：第 5 章初稿 5743 字，上限 4500 要求砍到 -22%，
        # 漂移规则只允许 ±10%。humanize 在两个互相矛盾的要求之间来回改了三轮
        # （5739 → 4656 → 5662），循环耗尽，整章报废。真实 trace 见
        # design/archive/pipeline_generation_ux_test_2026-07-26.md。
        # 太短是真缺陷（没写完）；太长只是啰嗦，交给 Red/人工判断。
        if count < lo:
            violations.append(f"字数不足: {count} 字（下限 {lo}）")
        elif count > hi:
            advisories.append(
                f"字数偏长: {count} 字（参考上限 {hi}）—— 篇幅由 draft/章纲决定，"
                "humanize 不得为压字数删情节（与下方漂移规则冲突）。"
                "若确需压缩，应在 outline/draft 阶段收口。")

        # ── Known AI-ism density (crude first pass; semantic slop is Red's job) ──
        hits: dict[str, int] = {}
        extra = [str(x) for x in (ns.load_style(base).get("extra_banned_phrases")
                                  or [])]
        for phrase in list(dict.fromkeys(ns.BANNED_PHRASES + extra)):
            c = prose.count(phrase)
            if c:
                hits[phrase] = c
        total = sum(hits.values())
        density = (total * 1000.0 / count) if count else 0.0
        singles = {p: c for p, c in hits.items() if c > BANNED_SINGLE_MAX}
        if density > BANNED_DENSITY_MAX or singles:
            detail = "、".join(f"{p}×{c}" for p, c in sorted(
                hits.items(), key=lambda kv: -kv[1])[:8])
            violations.append(
                f"AI高频套话超标（{total} 处 / 密度 {density:.1f}/千字）: {detail} "
                "— humanize 步骤应替换为具体的动作与感知描写")
        elif hits:
            advisories.append(
                "少量高频词（未超标）: "
                + "、".join(f"{p}×{c}" for p, c in hits.items()))

        # ── Per-book tics / character catchphrase caps / cross-chapter repeats ──
        v, a = voice_checks(base, prose, n)
        violations += v
        advisories += a

        # ── Meta markers ──
        found = [m for m in ns.META_MARKERS if m in prose]
        if found:
            violations.append(f"正文含元信息标记: {found} — 正文不得出现非故事内容")

        # ── Humanize fidelity: 润色只许改语言，不得动实质（对照 draft 初稿）──
        # Red 审的是初稿；humanize 之后没有第二次实质评审，人工也不会逐行 diff。
        # 这里用机械不变量兜住漂移（语义仍归 Red/人工）。draft 是真相源且完好，
        # 违规 → 回 humanize 重润即可。
        draft = draft_path.read_text(encoding="utf-8") if draft_path.is_file() else ""
        if not draft:
            # 看不见初稿 = 下面三条保真检查（标题/字数漂移/段落结构）全部消失，
            # 而闸门照样返回 passed:true —— 正文缺失是响的，初稿缺失原来是哑的，
            # 同一个工具两个文件两种待遇。这就是 godot_compile 的 blind_builder：
            # 检查器够得着但看不见，那是硬失败，不是跳过。初稿是 draft 步骤的产物，
            # 正常路径上必然存在；缺了就是布局/promotion 出了问题，不是润色的锅。
            #
            # 抛，不是记一条 violation。图上 `passed:false` 只有一条出边——回
            # humanize（max_loop:2, feedback）——而 humanize 只会重发正文，修不了
            # 一个缺失的初稿。记成 violation 就等于拿两轮 600s 的 LLM 让它对着自己
            # 的散文瞎改，然后死在"循环耗尽"上，真正的原因埋在最后一条反馈里。
            # 这是前置条件坏了，不是产出坏了，跟 state_probe 缺 bible 时抛
            # ValueError 是同一类：立刻失败、消息直指真凶。报告先落盘，供事后取证。
            blind = True
        else:
            d_title, f_title = _title_line(draft), _title_line(prose)
            if d_title and f_title and d_title != f_title:
                violations.append(
                    f"润色改了标题: 初稿『{d_title}』→ 终稿『{f_title}』——标题行不得改动")

            d_count = ns.char_count(draft)
            if d_count:
                delta = (count - d_count) / d_count * 100.0
                if delta > HUMANIZE_LEN_DELTA_MAX:
                    violations.append(
                        f"润色字数涨了 {delta:+.0f}%（初稿 {d_count} → 终稿 {count}），"
                        f"超出 +{HUMANIZE_LEN_DELTA_MAX:.0f}% —— 润色只改语言，"
                        "不得增写情节/段落/解释")
                elif delta < -HUMANIZE_LEN_DELTA_MAX:
                    advisories.append(
                        f"润色缩了 {delta:+.0f}%（初稿 {d_count} → 终稿 {count}）"
                        f"，超过 -{HUMANIZE_LEN_DELTA_MAX:.0f}% —— 去掉套话注水会缩，"
                        "本身正当（advisory）；删场景由上方段落结构检查拦截，"
                        "语义保真由 humanize_review 比对。")

            d_paras, f_paras = _para_count(draft), _para_count(prose)
            if d_paras and abs(f_paras - d_paras) > max(2, d_paras * HUMANIZE_PARA_TOLERANCE):
                violations.append(
                    f"润色改了段落结构: 初稿 {d_paras} 段 → 终稿 {f_paras} 段 —— "
                    "段落结构不得改动（只在句内与相邻句衔接处润色）")

        # ── Advisory-only: ending shape (real hook judgment is Red's) ──
        last_para = prose.rstrip().rsplit("\n", 1)[-1].strip()
        if last_para and last_para.endswith("。") and not any(
                ch in last_para for ch in "？！—…"):
            advisories.append(
                "章末最后一段以平稳句号收尾，无疑问/破折/省略号 — 复核是否留有钩子"
                "（advisory，由评审员判断）")

    passed = not violations and not blind
    report = {"passed": passed, "chapter": n, "blind_gate": blind,
              "violations": violations, "advisories": advisories}
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "continuity_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if blind:
        raise ValueError(
            f"continuity_check 无法执行润色保真对照：初稿缺失 {draft_path}。"
            "标题/字数漂移/段落结构三项检查全部无法进行，本章的润色实质上未被核对。"
            "这不是散文问题，重润没有用：draft 步骤的产物没有落到预期位置——检查 "
            "novel_chapter/draft 的 promotion 与 prose_step_dir 布局，修好后重跑本章。")

    result = {"passed": passed}
    if not passed:
        result["error"] = "continuity_check 未通过:\n- " + "\n- ".join(violations)
    return result
