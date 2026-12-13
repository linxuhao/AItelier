"""novel_neon — novel_chapter_neon's prose writer, one model call per pass.

Why a tool and not an agent step: an agent re-sends the whole context on every
turn, and novel_chapter's writer took 4-18 turns per draft. Here the context is
the probe bundle (~35k tokens), so the number of calls is the cost. Each pass is
exactly one call; a revise with nothing to fix is zero.

Both modes send the same system prompt and put the probe bundle first, so the
second call can hit the provider's prefix cache.

mode=check makes no call. The base draft is written outside the run, from a
probe bundle of its own, and its first line is a stamp of that bundle: the
chapter number and a fingerprint of each earlier chapter it saw in full. check
compares the stamp with this run's probe and stops the run before CP#1 when
they differ: a draft for another chapter, or one written before a chapter was
booked or edited, would put the wrong chapters under Neon.

Inputs, all from sibling step dirs under <ws>/<config>/:
  probe/novel_context.md   the bible + earlier chapters (required)
  probe/prior_chapters.json  the chapter number + full-text fingerprints (check)
  _seed/director_brief.md  the base draft: what happens and why (required)
  _feedback/write.md       author notes on the base draft from CP#1
  write/chapter_draft.md   the draft (revise)
  causal/causal_verdict.json  the causal checker's issues (revise, first pass)
  revise/chapter_final.md  last revised text; present only after a CP#2 reject
  _feedback/revise.md      author notes from CP#2 (revise, rejected round)
"""

import json
import re
import time
from pathlib import Path

_TEMPLATES = Path(__file__).resolve().parents[3] / "templates"
_MAX_OUTPUT = 40000


def _read(p: Path, what: str) -> str:
    if not p.is_file() or not p.read_text(encoding="utf-8").strip():
        raise ValueError(f"novel_neon: {what} missing or empty at {p}")
    return p.read_text(encoding="utf-8").strip()


_STAMP_RE = re.compile(r"\A<!--\s*novel_base\s+chapter=(\d+)\s+prior=(\S+)\s*-->[ \t]*\n?")


def make_stamp(manifest: dict) -> str:
    """The first line of a base draft: which bundle it was written from."""
    prior = ",".join(f"{k}:{v}" for k, v in sorted(
        manifest["full_text"].items(), key=lambda kv: int(kv[0]))) or "-"
    return f"<!-- novel_base chapter={int(manifest['chapter'])} prior={prior} -->"


def split_stamp(seed: str) -> tuple[dict | None, str]:
    """(the stamped manifest or None, the draft without its stamp)."""
    seed = seed.lstrip("\ufeff \t\r\n")
    m = _STAMP_RE.match(seed)
    if not m:
        return None, seed.strip()
    prior = {} if m.group(2) == "-" else dict(
        part.split(":", 1) for part in m.group(2).split(","))
    return {"chapter": int(m.group(1)), "full_text": prior}, seed[m.end():].strip()


def check_seed(stamped: dict | None, probed: dict) -> None:
    fix = "用 scripts/novel_base_draft.py 对当前小说仓库重新生成底稿，再启动这次运行。"
    if stamped is None:
        raise ValueError("novel_neon: 底稿首行没有 novel_base 章号戳，无法确认它是按哪一章、"
                         "哪几章前文写的。" + fix)
    if stamped["chapter"] != probed["chapter"]:
        raise ValueError(f"novel_neon: 底稿是第{stamped['chapter']}章的，这次运行要写第"
                         f"{probed['chapter']}章。" + fix)
    if stamped["full_text"] != probed["full_text"]:
        a, b = stamped["full_text"], probed["full_text"]
        diff = sorted({k for k in a.keys() | b.keys() if a.get(k) != b.get(k)}, key=int)
        raise ValueError(f"novel_neon: 底稿依据的前文和这次运行的前文不一致（第{'、'.join(diff)}"
                         f"章在底稿生成后有增、删或改）。" + fix)


def _template(name: str) -> str:
    return (_TEMPLATES / name).read_text(encoding="utf-8").strip()


def _paragraphs(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip()]


def latest_round(feedback: str) -> str:
    """The newest '## 反馈轮 #n' section of an accumulated feedback file."""
    parts = re.split(r"(?m)^(?=## 反馈轮)", feedback)
    return parts[-1].strip() if parts else ""


def format_issues(verdict: dict) -> str:
    out = []
    for i, it in enumerate(verdict.get("issues") or [], 1):
        if not isinstance(it, dict):
            continue
        quote, problem, fix = (str(it.get(k) or "").strip()
                               for k in ("quote", "problem", "fix"))
        line = f"{i}. 「{quote}」{problem}" if quote else f"{i}. {problem}"
        if fix:
            line += f" 改法：{fix}"
        out.append(line)
    return "\n".join(out)


def apply_patch(text: str, patch: dict) -> str:
    """Replace numbered paragraphs; '' deletes, '\\n' splits."""
    paras = _paragraphs(text)
    bad = [k for k in patch if not str(k).isdigit() or int(k) >= len(paras)]
    if bad:
        raise ValueError(f"novel_neon: patch names paragraphs that do not exist: {bad}")
    out = []
    for i, p in enumerate(paras):
        new = patch.get(str(i), p)
        if not isinstance(new, str):
            raise ValueError(f"novel_neon: patch value for paragraph {i} is not text")
        out += [x for x in new.split("\n") if x.strip()]
    return "\n\n".join(out) + "\n"


def _call(model: str, user: str, *, json_mode: bool) -> tuple[str, dict]:
    from core.ai_router import AIGateway
    gw = AIGateway(model, enable_thinking=True, max_output_tokens=_MAX_OUTPUT)
    t0 = time.time()
    text = gw.generate(_template("novel_neon_system.md"), user, is_json_mode=json_mode)
    meta = {"served_by": gw.active_model, "usage": gw.last_usage,
            "seconds": round(time.time() - t0, 1)}
    return text, meta


def novel_neon(*, mode: str, model: str = "neon", workspace_root: str = "",
               config_name: str = "", out_dir: str = "", **kwargs) -> dict:
    if not (workspace_root and config_name and out_dir):
        raise ValueError("novel_neon: workspace_root/config_name/out_dir not injected")
    if not (Path(workspace_root).is_absolute() and Path(out_dir).is_absolute()):
        raise ValueError("novel_neon: workspace_root and out_dir must be absolute")
    base = Path(workspace_root) / config_name
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    bundle = _read(base / "probe" / "novel_context.md", "probe bundle")
    stamped, seed = split_stamp(_read(base / "_seed" / "director_brief.md", "base draft (seed)"))
    if mode == "check":
        probed = json.loads(_read(base / "probe" / "prior_chapters.json", "probe chapter manifest"))
        check_seed(stamped, probed)
        result = {"passed": True, "chapter": probed["chapter"],
                  "full_text": sorted(probed["full_text"], key=int)}
        (out / "seed_check.json").write_text(json.dumps(result, ensure_ascii=False, indent=1),
                                             encoding="utf-8")
        return result
    head = f"{bundle}\n\n# 本章底稿（这一章里实际发生的事）\n\n{seed}\n\n"

    if mode == "write":
        notes = base / "_feedback" / "write.md"
        if notes.is_file() and notes.read_text(encoding="utf-8").strip():
            head += ("# 作者对底稿的意见（与底稿冲突时以作者为准）\n\n"
                     + notes.read_text(encoding="utf-8").strip() + "\n\n")
        text, meta = _call(model, head + _template("novel_neon_write.md"), json_mode=False)
        text = text.strip()
        if not text.startswith("#") or len(text) < 1000:
            raise ValueError(f"novel_neon: write returned no chapter ({len(text)} chars): {text[:200]!r}")
        (out / "chapter_draft.md").write_text(text + "\n", encoding="utf-8")
        meta.update(mode="write", called=True)
        (out / "neon_call.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"written": "chapter_draft.md", "chars": len(text), **meta}

    if mode != "revise":
        raise ValueError(f"novel_neon: unknown mode {mode!r} (check | write | revise)")

    previous = base / "revise" / "chapter_final.md"
    if previous.is_file():
        # A CP#2 reject: the causal issues were already applied to this text.
        current = _read(previous, "last revised text")
        notes = _read(base / "_feedback" / "revise.md", "author notes for the rejected round")
        task = "作者看完上一版，意见如下（以作者为准）：\n\n" + latest_round(notes)
        source = "author"
    else:
        current = _read(base / "write" / "chapter_draft.md", "draft")
        vpath = base / "causal" / "causal_verdict.json"
        verdict = json.loads(_read(vpath, "causal verdict"))
        task = format_issues(verdict)
        source = "causal"
    if not task.strip():
        (out / "chapter_final.md").write_text(current + "\n", encoding="utf-8")
        meta = {"mode": "revise", "called": False, "source": source, "changed": []}
        (out / "neon_call.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        return meta

    numbered = "\n".join(f"[{i}] {p}" for i, p in enumerate(_paragraphs(current)))
    prompt = (head + _template("novel_neon_revise.md")
              .replace("{{issues}}", task).replace("{{draft}}", numbered))
    raw, meta = _call(model, prompt, json_mode=True)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise ValueError(f"novel_neon: revise returned no JSON object: {raw[:200]!r}")
    patch = json.loads(m.group(0))
    if not isinstance(patch, dict):
        raise ValueError("novel_neon: revise must return a JSON object")
    final = apply_patch(current, patch)
    (out / "chapter_final.md").write_text(final, encoding="utf-8")
    (out / "patch.json").write_text(json.dumps(patch, ensure_ascii=False, indent=1), encoding="utf-8")
    meta.update(mode="revise", called=True, source=source, changed=sorted(patch, key=int))
    (out / "neon_call.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"written": "chapter_final.md", **meta}
