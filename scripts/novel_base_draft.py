#!/usr/bin/env python3
"""Write the causal base draft that seeds a novel_chapter_neon run.

Runs on the HOST, because the model (gpt-6.3-astra) is reached through the
codex CLI and its login, which the AItelier container does not have and
should not get. It assembles the same context the pipeline's probe step will
give Neon (state_probe over the novel repo), adds the director's intent for
the chapter, and asks Astra for the base draft: what happens in the chapter
and how the characters know and manage it. No tools, read-only sandbox, empty
working directory, so the model sees only what is in the prompt.

The draft's first line is a stamp of the bundle it was written from: the
chapter number and a fingerprint of each earlier chapter the bundle carried in
full. The run's seed_check step compares it with the run's own probe and stops
when they differ, so a draft made before another chapter was booked or edited
cannot be written up as the wrong chapter.

usage:
  scripts/novel_base_draft.py --repo NOVEL_REPO --out base.md [--intent FILE]
                              [--model gpt-6.3-astra] [--effort high] [--dry-run]

The output is the run's seed: launch novel_chapter_neon with it as seed_text
(at most 2000 characters, stamp included; the script refuses a longer draft
rather than cut it). Pass the file as it is, stamp and all. --dry-run writes the assembled prompt next to --out and calls nothing.
Prints JSON: {out, chars, sha256, chapter, prior, seconds}.
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEED_MAX_CHARS = 2000   # configs/novel_chapter_neon.yaml x-aitelier.seed_max_chars


def build_prompt(repo: Path, intent: str) -> tuple[str, dict]:
    """(prompt, manifest): the manifest is state_probe's prior_chapters.json,
    the chapter number and the full-text chapters the bundle carried."""
    sys.path.insert(0, str(ROOT))
    from aitelier.tools.state_probe.impl import state_probe
    with tempfile.TemporaryDirectory() as tmp:
        state_probe(project_root=str(repo), out_dir=tmp)
        bundle = (Path(tmp) / "novel_context.md").read_text(encoding="utf-8")
        manifest = json.loads((Path(tmp) / "prior_chapters.json").read_text(encoding="utf-8"))
    task = (ROOT / "templates" / "novel_base_draft.md").read_text(encoding="utf-8").strip()
    parts = [task, "# 材料\n\n" + bundle.strip()]
    if intent.strip():
        parts.append("# 导演对本章的意图\n\n" + intent.strip())
    return "\n\n".join(parts) + "\n", manifest


def stamped(text: str, manifest: dict) -> str:
    from aitelier.tools.novel_neon.impl import make_stamp
    return make_stamp(manifest) + "\n" + text.strip() + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", required=True, help="the novel's code repo (holds novel/bible)")
    ap.add_argument("--out", required=True, help="where to write the base draft")
    ap.add_argument("--intent", help="file with the director's intent for this chapter")
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--effort", default="high")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    out = Path(a.out).resolve()
    intent = Path(a.intent).read_text(encoding="utf-8") if a.intent else ""
    prompt, manifest = build_prompt(Path(a.repo).resolve(), intent)
    chapter = manifest["chapter"]
    if a.dry_run:
        p = out.with_suffix(".prompt.md")
        p.write_text(prompt, encoding="utf-8")
        print(json.dumps({"dry_run": True, "prompt": str(p), "prompt_chars": len(prompt),
                          "chapter": chapter}, ensure_ascii=False))
        return 0

    codex = shutil.which("codex")
    if not codex:
        print("codex CLI not found on PATH", file=sys.stderr)
        return 2
    t0 = time.time()
    with tempfile.TemporaryDirectory() as empty:
        proc = subprocess.run(
            [codex, "exec", "-m", a.model, "-c", f'model_reasoning_effort="{a.effort}"',
             "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
             "-C", empty, "-o", str(out), "-"],
            input=prompt, text=True, capture_output=True)
    if proc.returncode != 0 or not out.is_file():
        print(proc.stderr[-2000:], file=sys.stderr)
        return proc.returncode or 1
    text = out.read_text(encoding="utf-8").strip()
    if not text:
        print("codex returned an empty base draft", file=sys.stderr)
        return 1
    seed = stamped(text, manifest)
    out.write_text(seed, encoding="utf-8")
    report = {"out": str(out), "chars": len(seed),
              "sha256": hashlib.sha256(seed.encode()).hexdigest(),
              "chapter": chapter, "prior": sorted(manifest["full_text"], key=int),
              "seconds": round(time.time() - t0, 1)}
    print(json.dumps(report, ensure_ascii=False))
    if len(seed) > SEED_MAX_CHARS:
        print(f"base draft is {len(seed)} chars with its stamp, over the {SEED_MAX_CHARS}-char seed cap: "
              "trim it or rerun", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
