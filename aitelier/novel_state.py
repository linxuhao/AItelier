"""novel_state — shared state layer for the novel pipelines (novel_init / novel_chapter).

The novel's durable state lives under ``<code_repo>/novel/`` as plain files
(git-committed per chapter), following a double-entry model:

  novel/
    bible/                 ← "account balances" (current state, slow-changing)
      overview.md            总纲 (core conflict, growth arc, ending direction)
      compass.md             指南针 (endgame direction + active long lines)
      world.yaml             力量体系 / 地理 / 势力 / world rules
      pacing.yaml            爽点公式 / word-count & hook conventions (chapter RHYTHM)
      characters/<name>.yaml 人物卡 = CURRENT STATE only (profile + voice +
                             current balances, overwritten in place; no history)
      threads.yaml           伏笔登记表 (status/last hint/earliest_reveal node gate)
      arcs.yaml              故事线：有序剧情节点 nodes (plot PROGRESS)
    ledger/                ← "journal by account": append-only per-entity history,
      characters/<name>.jsonl  QUERY-ONLY (ledger_query / read) — never fed whole
      factions/<name>.jsonl    to the drafting context. One JSON object per line:
      settings/<name>.jsonl    {chapter, type, changes?, reason?, detail?, ...}
      threads/<name>.jsonl
      arcs/<name>.jsonl
    chapters/chNNNN/       ← immutable per-chapter record
      prose.md  summary.md  events.yaml   (events = "journal entries", append-only)
    state/
      digest.md            ← rolling recap: recent summaries full, older one-line
      index.yaml           ← derived index (never the source of truth)

PLOT IS NODE-DRIVEN, NOT CHAPTER-ANCHORED: an arc is an ordered list of plot
nodes ``{id, beat, status: pending|done, completed_chapter}``. The frontier
(what to write next) is DERIVED — the first non-done node — never stored as a
cursor. ``completed_chapter`` is a historical record, not a prediction; chapter
counts are never used to schedule plot. Threads gate their reveal on a node
(``earliest_reveal: {arc, node}``), mechanically checkable. pacing.yaml keeps
chapter-level rhythm (爽点密度/字数) — rhythm is per-chapter, progress is per-node.

``reconcile`` replays every chapter's events over the GENESIS BASELINE — the
git tag ``novel-genesis`` stamped by scaffold_bible (no duplicated snapshot
directory; git is the source of history) — and diffs the result against the
live bible. Drift means somebody bypassed the journal, and is reported loudly.

No database: the skillflow engine owns workflow enforcement, git owns audit.
"""

from __future__ import annotations

import sys as _bench_identity_sys
__bench_implementation_code__ = _bench_identity_sys._getframe().f_code

import copy
import json
import re
import shutil
import subprocess
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import yaml

# ── Layout ───────────────────────────────────────────────────────────────────

NOVEL_DIR = "novel"


def novel_root(workspace_root: str | Path) -> Path:
    return Path(workspace_root) / NOVEL_DIR


def bible_dir(ws) -> Path:
    return novel_root(ws) / "bible"


def characters_dir(ws) -> Path:
    return bible_dir(ws) / "characters"


def chapters_dir(ws) -> Path:
    return novel_root(ws) / "chapters"


def state_dir(ws) -> Path:
    return novel_root(ws) / "state"


def ledger_dir(ws) -> Path:
    return novel_root(ws) / "ledger"


GENESIS_TAG = "novel-genesis"  # git tag stamped by scaffold_bible = reconcile baseline


def chapter_dirname(n: int) -> str:
    return f"ch{n:04d}"


def chapter_dir(ws, n: int) -> Path:
    return chapters_dir(ws) / chapter_dirname(n)


def bible_exists(ws) -> bool:
    return bible_dir(ws).is_dir() and (bible_dir(ws) / "overview.md").is_file()


def git_toplevel(repo_root) -> Path | None:
    """Return Git's own worktree root, accepting both directories and gitfiles."""
    root = Path(repo_root)
    if not root.is_absolute() or not root.is_dir():
        return None
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=root,
        capture_output=True, text=True)
    if result.returncode != 0:
        return None
    try:
        return Path(result.stdout.strip()).resolve()
    except (OSError, RuntimeError):
        return None


def is_git_worktree_root(repo_root) -> bool:
    root = Path(repo_root)
    top = git_toplevel(root)
    return top is not None and top == root.resolve()


def git_commit(repo_root, message: str, subpath: str = "novel") -> bool:
    """Best-effort commit of the novel tree into the project's git repo, so the
    downloadable code repo carries per-chapter history. No-op (returns False) if
    the root isn't a git repo or git fails — content is never lost either way
    (the files are on disk; the immutable chapter records are the source of truth).
    Git identity comes from the container's AItelier gitconfig (ambient env)."""
    root = Path(repo_root)
    if not is_git_worktree_root(root):
        return False
    try:
        subprocess.run(["git", "add", subpath], cwd=root, check=True,
                       capture_output=True)
        # Nothing staged (no changes) → skip the commit cleanly.
        staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=root)
        if staged.returncode == 0:
            return False
        subprocess.run(["git", "commit", "-m", message], cwd=root, check=True,
                       capture_output=True)
        return True
    except Exception:
        import logging
        logging.getLogger("aitelier.novel").warning(
            "git_commit failed for %s", root, exc_info=True)
        return False


# ── YAML / text helpers ──────────────────────────────────────────────────────

def git_tag_genesis(repo_root) -> bool:
    """Stamp the current HEAD as the reconcile baseline. Idempotent-hostile on
    purpose: a second tagging attempt fails (scaffold must run once)."""
    root = Path(repo_root)
    if not is_git_worktree_root(root):
        return False
    try:
        subprocess.run(["git", "tag", GENESIS_TAG], cwd=root, check=True,
                       capture_output=True)
        return True
    except Exception:
        import logging
        logging.getLogger("aitelier.novel").warning(
            "git_tag_genesis failed for %s", root, exc_info=True)
        return False


def has_genesis_tag(repo_root) -> bool:
    root = Path(repo_root)
    if not is_git_worktree_root(root):
        return False
    r = subprocess.run(["git", "rev-parse", "-q", "--verify",
                        f"refs/tags/{GENESIS_TAG}"], cwd=root,
                       capture_output=True)
    return r.returncode == 0


def genesis_characters(repo_root) -> dict[str, dict] | None:
    """Baseline character cards read from the ``novel-genesis`` git tag —
    no duplicated snapshot directory; git IS the history. Returns None when
    the baseline is unavailable (no git / no tag), letting reconcile skip."""
    root = Path(repo_root)
    if not has_genesis_tag(root):
        return None
    try:
        ls = subprocess.run(
            # quotepath=false: Chinese filenames must come back verbatim, not
            # octal-escaped in quotes (which would break the .yaml suffix check
            # and the subsequent `git show`).
            ["git", "-c", "core.quotepath=false", "ls-tree", "-r",
             "--name-only", GENESIS_TAG, f"{NOVEL_DIR}/bible/characters/"],
            cwd=root, check=True, capture_output=True, text=True).stdout
        out: dict[str, dict] = {}
        for rel in ls.splitlines():
            rel = rel.strip()
            if not rel.endswith(".yaml"):
                continue
            show = subprocess.run(["git", "show", f"{GENESIS_TAG}:{rel}"],
                                  cwd=root, check=True, capture_output=True,
                                  text=True).stdout
            card = yaml.safe_load(show) or {}
            name = str(card.get("name") or Path(rel).stem)
            out[name] = card
        return out
    except Exception:
        import logging
        logging.getLogger("aitelier.novel").warning(
            "genesis_characters read failed for %s", root, exc_info=True)
        return None


def load_yaml(path: Path, default=None):
    if not path.is_file():
        return default
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if data is not None else default


def dump_yaml(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def char_count(text: str) -> int:
    """网文字数: non-whitespace character count (CJK prose convention)."""
    return len(re.sub(r"\s", "", text or ""))


_FNAME_BAD = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


def safe_filename(name: str) -> str:
    """Character names become filenames (Chinese is fine); strip path hazards."""
    cleaned = _FNAME_BAD.sub("_", (name or "").strip())
    return cleaned or "_unnamed"


# ── Transaction (all-or-nothing writes) ──────────────────────────────────────

# The two subtrees a chapter apply MUTATES. chapters/ is append-only, so it is
# not copied — the rollback just removes whatever the failed apply added.
_MUTABLE_SUBTREES = ("bible", "state", "ledger")


@contextmanager
def state_transaction(ws):
    """Make a block of novel-tree writes all-or-nothing.

    Snapshots bible/ + state/ and remembers which chapter dirs exist; if the
    body raises, the snapshot is restored and anything the failed run created is
    removed, leaving the tree byte-identical to what it was (``git status``
    clean — the novel tree is a git repo, so the guarantee is checkable).

    Why: apply_state wrote the chapter record, THEN posted the events. A refusal
    on the second event (live: 王超 had no card, chapter 5) left ch0005/ on disk
    with index.yaml still saying 4 chapters — after which every retry failed
    differently, because the next chapter number is derived from the dirs on
    disk while the journal declared the old one. Recovering that needed a human
    who knew the internals.
    """
    root = novel_root(ws)
    backup = Path(tempfile.mkdtemp(prefix="novel_txn_"))
    saved = {name: (root / name).is_dir() for name in _MUTABLE_SUBTREES}
    for name, existed in saved.items():
        if existed:
            shutil.copytree(root / name, backup / name, symlinks=True)
    chapters = chapters_dir(ws)
    before = {p.name for p in chapters.iterdir()} if chapters.is_dir() else set()
    try:
        yield
    except BaseException as exc:
        try:
            _rollback(root, backup, saved, before)
        except Exception as rb:
            # Never hide the original cause, and never claim a clean tree we
            # did not restore — this one needs a human.
            raise RuntimeError(
                f"novel state ROLLBACK FAILED ({rb}) after {exc!r} — the tree "
                f"under {root} may be partially written; `git status` / "
                "`git checkout` it before retrying") from exc
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)


def _rollback(root: Path, backup: Path, saved: dict[str, bool],
              before: set[str]) -> None:
    for name, existed in saved.items():
        live = root / name
        if live.is_dir():
            shutil.rmtree(live)
        if existed:
            shutil.copytree(backup / name, live, symlinks=True)
    chapters = root / "chapters"
    if chapters.is_dir():
        for p in chapters.iterdir():
            if p.name in before:
                continue
            shutil.rmtree(p) if p.is_dir() else p.unlink()


# ── Chapter numbering ────────────────────────────────────────────────────────

_CH_RE = re.compile(r"^ch(\d{4})$")


def written_chapters(ws) -> list[int]:
    d = chapters_dir(ws)
    if not d.is_dir():
        return []
    out = []
    for p in d.iterdir():
        m = _CH_RE.match(p.name)
        if m and p.is_dir() and (p / "prose.md").is_file():
            out.append(int(m.group(1)))
    return sorted(out)


def next_chapter_number(ws) -> int:
    done = written_chapters(ws)
    return (done[-1] + 1) if done else 1


# ── Ledger (append-only, query-only history) vs current state ───────────────
#
# Cards and other bible entities are CURRENT STATE: overwritten in place, small,
# what the drafting context reads. Every per-chapter change is ALSO appended to
# the entity's ledger file — the queryable history ("尹骁第8章右臂怎样了"). The
# ledger is never dumped into a prompt; agents look things up with ledger_query
# or by reading one entity's file.

LEDGER_KINDS = ("characters", "factions", "settings", "threads", "arcs")

# A change key that only describes THIS chapter (本章行动/本章表现…) is a
# journal fact, not a balance: it goes to the ledger but never into the card,
# otherwise it lingers as a stale "current" field forever.
TRANSIENT_KEY_PREFIXES = ("本章", "this_chapter")


def is_transient_key(key) -> bool:
    return str(key).startswith(TRANSIENT_KEY_PREFIXES)


def ledger_path(ws, kind: str, name: str) -> Path:
    if kind not in LEDGER_KINDS:
        raise ValueError(f"ledger: unknown kind {kind!r} (one of {LEDGER_KINDS})")
    return ledger_dir(ws) / kind / f"{safe_filename(str(name))}.jsonl"


def ledger_append(ws, kind: str, name: str, entry: dict) -> None:
    path = ledger_path(ws, kind, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"entity": str(name), **entry}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def read_ledger(ws, kind: str, name: str) -> list[dict]:
    path = ledger_path(ws, kind, name)
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def query_ledger(ws, kind: str | None = None, name: str | None = None,
                 chapter: int | None = None, chapter_from: int | None = None,
                 chapter_to: int | None = None, field: str | None = None,
                 entry_type: str | None = None, limit: int | None = None
                 ) -> list[dict]:
    """Filter ledger rows. ``field`` keeps rows whose ``changes`` touch that key
    (substring match on the key, so 右臂 finds 右臂伤 too). Rows come back in
    chapter order, each tagged with its ``kind``; ``limit`` keeps the LAST n."""
    kinds = [kind] if kind else list(LEDGER_KINDS)
    rows: list[dict] = []
    for k in kinds:
        if name:
            files = [ledger_path(ws, k, name)]
        else:
            d = ledger_dir(ws) / k
            files = sorted(d.glob("*.jsonl")) if d.is_dir() else []
        for f in files:
            if not f.is_file():
                continue
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                c = r.get("chapter")
                if chapter is not None and c != chapter:
                    continue
                if chapter_from is not None and (c is None or c < chapter_from):
                    continue
                if chapter_to is not None and (c is None or c > chapter_to):
                    continue
                if entry_type and r.get("type") != entry_type:
                    continue
                if field and not any(field in str(key)
                                     for key in (r.get("changes") or {})):
                    continue
                rows.append({"kind": k, **r})
    rows.sort(key=lambda r: (r.get("chapter") or 0))
    if limit is not None and int(limit) > 0:
        rows = rows[-int(limit):]
    return rows


# ── Characters ───────────────────────────────────────────────────────────────

def load_characters(ws) -> dict[str, dict]:
    """Canonical name → card. Keyed on ``name`` ONLY — an alias is not a key
    here (``alias_owners`` maps those), because the key is also what
    ``character_path`` turns into a filename: indexing 郑队 → 郑毅's card would
    make the next write land in 郑队.yaml and split the character in two."""
    out: dict[str, dict] = {}
    d = characters_dir(ws)
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.yaml")):
        card = load_yaml(p, {})
        name = str(card.get("name") or p.stem)
        card.setdefault("name", name)
        out[name] = card
    return out


def character_path(ws, name: str) -> Path:
    return characters_dir(ws) / f"{safe_filename(name)}.yaml"


def alias_owners(characters: dict[str, dict]) -> dict[str, str]:
    """alias → the canonical name whose card carries it.

    Cards keep ``aliases`` (郑毅 → 郑队/老郑) because that is what the prose
    actually says, and appearances get logged under whichever form the chapter
    used. Everything downstream keys on the canonical name, so an alias reads as
    an unknown character — and "unknown character" is one `create: true` away
    from a SECOND card for somebody who already has one. A real character's own
    name never resolves as someone else's alias.
    """
    out: dict[str, str] = {}
    for canonical, card in characters.items():
        for a in card.get("aliases") or []:
            a = str(a).strip()
            if a and a not in characters:
                out.setdefault(a, canonical)
    return out


# ── Events (journal entries) ─────────────────────────────────────────────────

KNOWN_ENTITY_TYPES = ("character", "protagonist", "faction", "world_setting")


def _find_protagonist(characters: dict[str, dict]) -> str | None:
    for name, card in characters.items():
        if card.get("is_protagonist") or card.get("role") == "protagonist":
            return name
    return None


def _appeared_in(ws, name: str) -> list:
    """Chapters this character has been ON STAGE in, per the reverse index.

    Only used to make the "no card yet" refusal legible: appearing is recorded
    in `by_character` (built from each chapter's appearances), while a CARD is
    only created when the character first gets a booked event. Those are two
    different facts and the error is exactly the place people confuse them.
    Best-effort — a missing or unreadable index must never turn a clear
    validation error into a crash.
    """
    try:
        index = load_yaml(state_dir(ws) / "index.yaml", {}) or {}
        return [c for c in (index.get("by_character") or {}).get(name, [])
                if isinstance(c, int)]
    except Exception:
        return []


def _no_card_error(ws, name: str) -> ValueError:
    """Teach, don't just refuse. `create` asks "does a card exist yet?", but it
    READS as "is this person new to the story?" — and an agent that has read the
    earlier chapters answers the second question truthfully and is refused.
    Live: chapter 5 wrote create:false for 王超, on stage since chapter 3 but
    never given a booked event, so he had no card."""
    seen = sorted(_appeared_in(ws, name))
    where = (f"（他在第 {', '.join(map(str, seen))} 章出场过，"
             "但从没记过事件，所以没有档案）" if seen
             else "（此前从未出现）")
    return ValueError(
        f"events: 角色『{name}』还没有档案{where}。"
        f"给某角色第一次记事件时必须写 create: true —— 它会建档并"
        f"记下开账状态。`create` 问的是「档案存在吗」，"
        f"不是「这人是不是新出场的」：出场不建档，记事件才建档。")


def validate_events(ws, events: list[dict]) -> None:
    """Every refusal ``apply_events`` can make, raised BEFORE the first write.

    This is where the entity guards live now. They used to fire mid-loop, after
    earlier entries had already been dumped to disk: chapter 5 booked 林凌漆's
    card and then raised on 王超, so the chapter files and the ledger
    disagreed. Entities created earlier in the same list count as known, so a
    ``create: true`` entry followed by a second entry for the same name passes.
    """
    characters = load_characters(ws)
    known = set(characters)
    aliases = alias_owners(characters)
    protagonist = _find_protagonist(characters)
    factions = set((load_yaml(bible_dir(ws) / "world.yaml", {}) or {})
                   .get("factions") or {})

    for ev in events or []:
        etype = ev.get("entity_type")
        name = str(ev.get("entity_name") or "")
        if etype not in KNOWN_ENTITY_TYPES:
            raise ValueError(f"events: unknown entity_type {etype!r} (entry: {ev})")
        if not name:
            raise ValueError(f"events: entity_name missing (entry: {ev})")

        if etype in ("character", "protagonist"):
            if etype == "protagonist" and name not in known and protagonist:
                name = protagonist
            if name not in known:
                # An alias is never a new person — and `create: true` on one
                # would write a second card for somebody who already has one.
                if name in aliases:
                    raise ValueError(
                        f"events: 『{name}』是『{aliases[name]}』的别名（见其角色卡"
                        f"的 aliases），不是另一个人。记账一律用本名"
                        f"『{aliases[name]}』——用别名建卡会把同一个人拆成两张卡，"
                        "此后余额各记各的。正文里怎么称呼不影响分录用哪个名字。")
                if not ev.get("create"):
                    raise _no_card_error(ws, name)
                known.add(name)
        elif etype == "faction" and name not in factions:
            if not ev.get("create"):
                raise ValueError(
                    f"events: faction '{name}' not in world.yaml and create!=true")
            factions.add(name)


# A thread LABEL is prose-adjacent: the model quoting threads.yaml can drop the
# Chinese quotes, wrap the name in markdown emphasis, or pad it with spaces —
# and each of those was measured (base 65f141c6) to pass validate_refs and then
# silently create a SECOND thread of its own instead of touching the registered
# one. That new thread is {name, status: open, introduced_chapter} plus the
# fields the register entry itself supplies (description / type / importance /
# earliest_reveal) — never the registered thread's fields, so the entry is
# booked against a thread nobody meant. The padded shape also filed its register
# ledger row in the REAL thread's file (ledger_path -> safe_filename strips the
# padding), so threads.yaml and the ledger diverged.
#
# The comparison key therefore strips DECORATION, not meaning: NFKC (full-width
# forms and the ideographic space fold to their plain counterparts) then every
# quote character and markdown emphasis mark, then surrounding whitespace. Two
# labels with the same key are the same thread for the purpose of refusing a
# duplicate — deliberately NOT a rename/alias mechanism (issue
# iss-4d597e6a94194351 stays separate): nothing is written under the key, the
# refusal just names the registered label to use instead.
_THREAD_DECORATION = frozenset("\"'“”‘’「」『』*_`")


def thread_key(name) -> str:
    """Comparison key for a thread label: NFKC + strip decoration."""
    text = unicodedata.normalize("NFKC", str(name or ""))
    return "".join(ch for ch in text if ch not in _THREAD_DECORATION).strip()


def validate_refs(ws, record: dict) -> None:
    """Every reference a journal makes to something that must already exist.

    The sibling of ``validate_events``, for the OTHER three journal lists, and
    raised before the first write for the same reason: a chapter is booked, the
    journal is archived, and then the reference silently goes nowhere. Live
    shapes of that loss, all of them warnings nobody reads in
    apply_report.json:

      * ``thread_updates`` naming a thread that is not in threads.yaml with an
        action other than ``register`` — the hint is dropped, the thread keeps
        its old ``last_hint``, and threads/<name>.jsonl never gets a row.
      * ``arc_updates`` naming an arc that is not in arcs.yaml (or a node id
        that arc does not have) — the claimed node completion vanishes and the
        frontier never advances.
      * ``appearances`` naming an ALIAS of an existing card — the card's
        ``last_appearance`` is never set and the reverse index files the alias
        as a second person: the "one person, two cards" split that
        ``validate_events`` already refuses for events[].

    ``register`` is the legal way to name a NEW thread, so a ``register`` entry
    passes (and a later hint on that same name in the same journal passes too).
    It names a NEW thread and nothing else: ``register`` on a label that is
    already in threads.yaml is refused (it would silently drop the entry's
    description/importance and never touch the registered thread — hint/resolve/
    abandon are what act on an existing one), and so is ``register`` on a label
    whose ``thread_key`` matches a registered label only because decoration
    (quotes / markdown / whitespace) was stripped — that shape used to create a
    second thread of its own, carrying the fields the entry supplies (just
    {name, status, introduced_chapter} when it supplies none) and none of the
    registered thread's. An appearance for a name with no card that is nobody's
    alias still books — 出场不建档,记事件才建档 — and that stays a warning.

    ``replay_chapter`` deliberately does NOT call this: it replays historic
    journals and migrations, so it must stay as tolerant as the code that wrote
    them.
    """
    record = record or {}
    characters = load_characters(ws)
    aliases = alias_owners(characters)

    threads = load_yaml(bible_dir(ws) / "threads.yaml", []) or []
    file_labels = {str(t.get("name")) for t in threads}
    known_threads = set(file_labels)
    # thread_key -> the label it belongs to (file order, first one wins: the
    # established label is what a decorated variant is told to use).
    registered_keys: dict[str, str] = {}
    for t in threads:
        registered_keys.setdefault(thread_key(t.get("name")), str(t.get("name")))
    same_journal: set[str] = set()   # keys named earlier in THIS journal
    for up in record.get("thread_updates") or []:
        name = str(up.get("name") or "")
        action = up.get("action")
        if name in known_threads:
            if action != "register":
                continue
            if name not in file_labels:
                # Registered earlier in this same journal (the legal
                # register-then-hint rule), not in threads.yaml — say the true
                # one, and that one registration is enough.
                raise ValueError(
                    f"thread_updates: 伏笔『{name}』本条日记里前面已经用 register "
                    f"命名过了 —— 一条里登记一次就够，重复 register 不会更新 "
                    f"description / importance，也什么都不会写。后面要记它对本章"
                    f"做了什么，请用动作 hint / resolve / abandon（detail 写正文里"
                    f"怎么提的）。")
            raise ValueError(
                f"thread_updates: 伏笔『{name}』已经登记在 threads.yaml 里了 —— "
                f"register 只给新伏笔命名，不会更新已登记伏笔的任何字段"
                f"（description / importance / earliest_reveal 都保持原样），"
                f"所以这一条什么也不会写。已登记的伏笔请用动作 hint（本章提到一笔）"
                f"/ resolve（已揭开）/ abandon（放弃）记账；要改它的描述、重要度或"
                f"揭示节点，直接改 threads.yaml 里的『{name}』那一条"
                f"（那是当前状态，不是本章日记能改的）。")
        key = thread_key(name)
        owner = registered_keys.get(key)
        if owner is not None:
            # A near-miss: the same thread written with decoration stripped.
            # Which refusal/teaching applies depends on the action — telling a
            # hint author what REGISTERING the variant would create is the same
            # "teaches the wrong thing" defect this check exists to remove.
            where = ("本条日记前面刚用 register 命名的" if key in same_journal
                     else " threads.yaml 里已登记的")
            same = (f"thread_updates: 伏笔『{name}』与{where}『{owner}』是同一个"
                    f"伏笔 —— 两者只差引号、markdown 星号/反引号或首尾空白这类"
                    f"装饰（比较时先 NFKC 归一，再去掉这些装饰）。")
            if action != "register":
                raise ValueError(
                    same +
                    f"动作 {action!r} 只能记在已登记的标签上：写成变体形状，"
                    f"threads.yaml 里匹配不到任何一个伏笔，这条更新会被直接丢掉"
                    f"（last_hint / 状态不变，账本也不会多出一行）。请一字不差地"
                    f"沿用『{owner}』：正文里怎么称呼不影响分录用哪个名字。若这确实"
                    f"是另一条新伏笔，请给它一个与已登记标签不同的名字，并在同一条"
                    f"日记里先用 action: \"register\" 给它命名。")
            # What that shell would carry, measured on 65f141c6: the
            # registration branch of apply_thread_updates copies description /
            # type / importance / earliest_reveal off the journal entry when it
            # supplies them, so a refusal that always says "no description /
            # importance" is false for exactly the journies that carry them.
            carried = [k for k in ("description", "type", "importance",
                                   "earliest_reveal") if up.get(k) is not None]
            fields = ("只有 name / status / introduced_chapter"
                      if not carried else
                      "name / status / introduced_chapter 加上这条日记里给的 "
                      + " / ".join(carried) + f"（挂在这条新伏笔身上，不是『{owner}』）")
            raise ValueError(
                same +
                f"register 只给新伏笔命名：按这个变体形状登记，threads.yaml 里会"
                f"多出与『{owner}』并存的第二条伏笔（{fields}，没有『{owner}』的 "
                f"hint 历史），并给它记一条 register 账本行。账本行的去处看名字差在"
                f"哪：文件名按 safe_filename 清洗（markdown 的 * 与文件名禁用字符换"
                f"成下划线，中文引号原样保留），所以多数这类变体自成另一个 ledger "
                f"文件；但清洗后也可能与『{owner}』同名 —— 只差首尾空白时正是如此，"
                f"那条 register 行就落进已登记伏笔的 ledger，表里多一条伏笔、账本"
                f"却挂在『{owner}』名下，threads.yaml 与 ledger 从此对不上。请一字"
                f"不差地沿用『{owner}』。若确实是另一条伏笔，换一个与已登记标签不"
                f"同的名字。")
        if action == "register":
            known_threads.add(name)   # newly named here; later hints may use it
            registered_keys.setdefault(key, name)
            same_journal.add(key)
            continue
        raise ValueError(
            f"thread_updates: 伏笔『{name}』不在 threads.yaml 里，动作 "
            f"{action!r} 无处可记（hint/resolve/abandon 都只能作用于已登记的"
            f"伏笔）。新伏笔必须在同一条里用 action: \"register\" 登记 —— "
            f"register 是给新伏笔命名的唯一合法写法，登记之后 hint/resolve "
            f"才有落处；若是笔误，请改用 threads.yaml 里的当前名字："
            f"{'、'.join(sorted(known_threads)) or '（threads.yaml 里还没有伏笔）'}。"
            f"也可能是这个伏笔在写本章日记之后被改过名（threads.yaml 已换成新"
            f"名字）：那说明这份日记已过期 —— 要么按当前 canon 重跑本章重新生成"
            f"日记，要么把日记里的名字改成当前标签。")

    arcs = load_yaml(bible_dir(ws) / "arcs.yaml", []) or []
    arcs_by_name = {str(a.get("name")): a for a in arcs}
    for up in record.get("arc_updates") or []:
        name = str(up.get("name") or "")
        arc = arcs_by_name.get(name)
        if arc is None:
            raise ValueError(
                f"arc_updates: 故事线『{name}』不在 arcs.yaml 里，这一章声明的"
                f"节点完成无处可记。故事线是设计阶段定下的结构，不能按章新建 —— "
                f"只能记到已有故事线上："
                f"{'、'.join(sorted(arcs_by_name)) or '（arcs.yaml 里还没有故事线）'}。")
        node_ids = {str(nd.get("id")) for nd in (arc.get("nodes") or [])}
        for nid in up.get("nodes_completed") or []:
            if str(nid) in node_ids:
                continue
            raise ValueError(
                f"arc_updates: 故事线『{name}』没有节点『{nid}』—— 它的节点只有："
                f"{'、'.join(sorted(node_ids)) or '（这条故事线还没有节点）'}。"
                f"节点完成只能记在已存在的节点上（节点由 arcs.yaml 定义，章内不能"
                f"新增）；若这一章没走完任何节点，nodes_completed 留空即可。")

    for ap in record.get("appearances") or []:
        name = str(ap.get("name") or "")
        canonical = aliases.get(name)
        if canonical is None:
            continue                  # no card is still a legal walk-on (warning)
        raise ValueError(
            f"appearances: 『{name}』是『{canonical}』的别名（见其角色卡的 "
            f"aliases），不是另一个人。出场一律记本名『{canonical}』—— 用别名"
            f"记出场，档案的 last_appearance 记不上，反向索引里还会多出一个"
            "人（一个人两张卡，此后余额各记各的）。正文里怎么称呼不影响"
            "分录用哪个名字。")


def apply_events(ws, events: list[dict], chapter: int) -> list[str]:
    """Post journal entries to the bible balances. Returns human warnings.

    Character/protagonist changes OVERWRITE the card's current state (a
    ``null`` value clears a stale key; 本章* keys are journal-only) and the full
    entry {chapter, changes, reason} is appended to the entity's LEDGER file —
    the card is a snapshot, the ledger is the time series. Unknown entities are a hard error unless
    the entry carries ``create: true`` (new characters must be deliberate) —
    checked for the WHOLE list up front, so a bad entry writes nothing.
    """
    warnings: list[str] = []
    validate_events(ws, events)
    characters = load_characters(ws)
    world_path = bible_dir(ws) / "world.yaml"
    world = load_yaml(world_path, {}) or {}

    for ev in events or []:
        etype = ev.get("entity_type")
        name = str(ev.get("entity_name") or "")
        changes = ev.get("changes") or {}
        reason = str(ev.get("reason") or "")

        if etype in ("character", "protagonist"):
            if etype == "protagonist" and name not in characters:
                resolved = _find_protagonist(characters)
                if resolved:
                    name = resolved
            card = characters.get(name)
            created = card is None
            if card is None:                # validated above: carries create:true
                card = {"name": name, "status": "alive"}
                characters[name] = card
            # Guardrails the reviewer relies on:
            if card.get("status") == "dead" and changes.get("status") not in ("alive",):
                warnings.append(
                    f"character '{name}' is dead but received changes "
                    f"({list(changes)}) — check for 吃书")
            old_p = card.get("power_level")
            new_p = changes.get("power_level")
            if isinstance(old_p, (int, float)) and isinstance(new_p, (int, float)) \
                    and new_p < old_p:
                warnings.append(
                    f"character '{name}' power_level regressed {old_p}→{new_p} "
                    f"(reason: {reason or 'none'})")
            card.pop("progression", None)   # legacy in-card history (see migrate)
            _overwrite(card, changes)
            if created:
                # Opening balance = the state the character ENTERS the story
                # with (this first entry applied). Genesis-cast cards get
                # theirs from scaffold_bible; this covers mid-book arrivals so
                # every card can feed the probe's 初始→现在 two-point view.
                card["initial"] = {k: v for k, v in card.items()
                                   if k not in ("initial", "progression")}
            ledger_append(ws, "characters", name, {
                "chapter": chapter, "type": "create" if created else "event",
                "changes": changes, "reason": reason})
            dump_yaml(character_path(ws, name), card)

        elif etype == "faction":
            factions = world.setdefault("factions", {})
            entry = factions.setdefault(name, {})   # validated: known or create
            entry.pop("progression", None)          # legacy in-bible history
            _overwrite(entry, changes)
            ledger_append(ws, "factions", name, {
                "chapter": chapter, "type": "event", "changes": changes,
                "reason": reason})
            dump_yaml(world_path, world)

        else:  # world_setting
            settings = world.setdefault("settings", {})
            created = name not in settings
            entry = settings.setdefault(name, {})
            if isinstance(entry, dict):
                _overwrite(entry, changes)
                if created:
                    # Opening balance for a setting born mid-book (e.g. 灵气浓度
                    # first measured in ch.1) — lets the probe show 初始→现在.
                    entry["initial"] = {k: v for k, v in changes.items()
                                        if v is not None
                                        and not is_transient_key(k)}
            else:
                settings[name] = changes
            ledger_append(ws, "settings", name, {
                "chapter": chapter, "type": "event", "changes": changes,
                "reason": reason})
            dump_yaml(world_path, world)

    return warnings


def _overwrite(entry: dict, changes: dict) -> None:
    """Current-state write: last value wins, ``None`` clears, 本章* skipped."""
    for k, v in (changes or {}).items():
        if is_transient_key(k):
            continue
        if v is None:
            entry.pop(k, None)
        else:
            entry[k] = v


def log_appearances(ws, appearances: list[dict], chapter: int) -> list[str]:
    """Update characters' last_appearance (current state) and append an
    appearance row to their ledger (the 防配角蒸发 history)."""
    warnings: list[str] = []
    characters = load_characters(ws)
    for ap in appearances or []:
        name = str(ap.get("name") or "")
        card = characters.get(name)
        if card is None:
            warnings.append(f"appearance logged for unknown character '{name}'")
            continue
        card.pop("progression", None)       # legacy in-card history
        card["last_appearance"] = chapter
        if not card.get("first_appearance"):
            card["first_appearance"] = chapter
        row = {"chapter": chapter, "type": "appearance"}
        if ap.get("importance") is not None:
            row["importance"] = ap.get("importance")
        ledger_append(ws, "characters", name, row)
        dump_yaml(character_path(ws, name), card)
    return warnings


# ── Plot nodes (arcs) / threads — NODE-DRIVEN, chapter numbers are records ───

def arc_frontier(arc: dict) -> dict | None:
    """The first non-done node = what this arc advances next. DERIVED, never
    stored — no cursor state to rot. None when the arc is fully done."""
    for node in arc.get("nodes") or []:
        if node.get("status") != "done":
            return node
    return None


def node_done(arcs: list[dict], arc_name: str, node_id: str) -> bool:
    for a in arcs:
        if str(a.get("name")) == str(arc_name):
            for nd in a.get("nodes") or []:
                if str(nd.get("id")) == str(node_id):
                    return nd.get("status") == "done"
    return False


def thread_revealable(thread: dict, arcs: list[dict]) -> bool:
    """A thread may be RESOLVED only after its gate node is done. No gate =
    always revealable. Mechanically checkable — no chapter predictions."""
    gate = thread.get("earliest_reveal")
    if not isinstance(gate, dict):
        return True
    return node_done(arcs, gate.get("arc", ""), gate.get("node", ""))


def absorb_legacy_hints(t: dict) -> None:
    """Pre-ledger threads carried ``hints: [...]``; fold it into the
    current-state summary (the history itself is the thread's ledger)."""
    if "hints" not in t:
        return
    hints = t.pop("hints") or []
    if hints:
        t["hint_count"] = len(hints)
        t["last_hint_chapter"] = hints[-1].get("chapter")
        t["last_hint"] = hints[-1].get("hint", "")


def apply_thread_updates(ws, updates: list[dict], chapter: int) -> list[str]:
    """Post thread updates to threads.yaml + each thread's ledger.

    TOLERANT BY CONTRACT: this is what ``replay_chapter`` re-books historic
    journals through, so it must never raise — an unknown name or an action that
    does not apply is a warning, never an error (``validate_refs`` is the strict
    gate, and only apply_state calls it).

    ``register`` names a NEW thread only. On a label that is already in
    threads.yaml it used to fall through to "unknown action 'register'" — which
    reads as "register is not a real action", the exact opposite of what the
    docs teach — while also silently writing nothing. It now says the accurate
    thing and still writes nothing for that entry: no ledger row, and
    threads.yaml is not rewritten.
    """
    warnings: list[str] = []
    path = bible_dir(ws) / "threads.yaml"
    threads = load_yaml(path, []) or []
    original = copy.deepcopy(threads)
    arcs = load_yaml(bible_dir(ws) / "arcs.yaml", []) or []
    by_name = {str(t.get("name")): t for t in threads}
    for up in updates or []:
        name = str(up.get("name") or "")
        action = up.get("action")
        t = by_name.get(name)
        if t is None:
            if action == "register":
                t = {"name": name, "status": "open",
                     "introduced_chapter": chapter}
                for k in ("description", "type", "importance", "earliest_reveal"):
                    if up.get(k) is not None:
                        t[k] = up[k]
                threads.append(t)
                by_name[name] = t
                ledger_append(ws, "threads", name, {
                    "chapter": chapter, "type": "register",
                    "detail": up.get("detail", "")})
                continue
            warnings.append(f"thread update for unknown thread '{name}' ({action})")
            continue
        if action == "register":
            # Already registered. register only names a NEW thread: it neither
            # updates description/importance nor books a ledger row, so say that
            # instead of "unknown action 'register'" and write nothing.
            warnings.append(
                f"thread '{name}' is already registered in threads.yaml — "
                f"register only names a NEW thread, it does not update an "
                f"existing one (description/importance/reveal gate unchanged); "
                f"use hint/resolve/abandon to record what this chapter did with "
                f"it, or edit threads.yaml directly. Nothing written.")
            continue
        absorb_legacy_hints(t)
        if action in ("hint", "resolve", "abandon"):
            ledger_append(ws, "threads", name, {
                "chapter": chapter, "type": action,
                "detail": up.get("detail", "")})
        if action == "hint":
            # Current state keeps only the latest hint + a count; the full
            # hint history is the thread's ledger.
            t["hint_count"] = int(t.get("hint_count") or 0) + 1
            t["last_hint_chapter"] = chapter
            t["last_hint"] = up.get("detail", "")
        elif action == "resolve":
            if not thread_revealable(t, arcs):
                gate = t.get("earliest_reveal", {})
                warnings.append(
                    f"thread '{name}' resolved BEFORE its gate node "
                    f"{gate.get('arc')}/{gate.get('node')} is done — 提前揭开?")
            t["status"] = "resolved"
            t["resolution_chapter"] = chapter   # historical record, not a plan
            t["resolution"] = up.get("detail", "")
        elif action == "abandon":
            t["status"] = "abandoned"
            t["abandon_reason"] = up.get("detail", "")
        else:
            warnings.append(f"thread '{name}': unknown action {action!r}")
    # Rewrite only when something actually changed, so an entry that writes
    # nothing leaves threads.yaml byte-identical (hand-formatting included); a
    # missing file is still created, as before.
    if threads != original or not path.is_file():
        dump_yaml(path, threads)
    return warnings


# The only keys an arc_updates entry may carry. Anything else has no reader:
# it books nothing, so it must be warned about instead of silently dropped
# (replay_chapter re-books historic journals through apply_arc_updates, so
# this stays a warning — never a raise).
ARC_UPDATE_KEYS = ("name", "nodes_completed", "notes")


def apply_arc_updates(ws, updates: list[dict], chapter: int) -> list[str]:
    """Post node completions. A chapter declares which plot nodes it FINISHED
    (possibly none — advancing a multi-chapter node is fine). completed_chapter
    is written as a record; when every node is done the arc auto-completes.
    A key outside ARC_UPDATE_KEYS is ignored with a warning naming it."""
    warnings: list[str] = []
    path = bible_dir(ws) / "arcs.yaml"
    arcs = load_yaml(path, []) or []
    by_name = {str(a.get("name")): a for a in arcs}
    for up in updates or []:
        name = str(up.get("name") or "")
        for key in up:
            if str(key) in ARC_UPDATE_KEYS:
                continue
            warnings.append(
                f"arc '{name}': unknown key '{key}' ignored — arc_updates 只读 "
                f"name / nodes_completed / notes。这一章走完的节点必须写进 "
                f"nodes_completed（[node_id, ...]，节点 id 见 arcs.yaml）；"
                f"键『{key}』没有任何读者，写在这里不会记账。")
        a = by_name.get(name)
        if a is None:
            warnings.append(f"arc update for unknown arc '{name}'")
            continue
        nodes = a.get("nodes") or []
        by_id = {str(nd.get("id")): nd for nd in nodes}
        for nid in up.get("nodes_completed") or []:
            nd = by_id.get(str(nid))
            if nd is None:
                warnings.append(f"arc '{name}': unknown node '{nid}'")
                continue
            if nd.get("status") == "done":
                warnings.append(f"arc '{name}': node '{nid}' already done")
                continue
            # Out-of-order completion (skipping pending predecessors) is
            # suspicious but not forbidden — plots can interleave. Warn only.
            frontier = arc_frontier(a)
            if frontier is not None and str(frontier.get("id")) != str(nid):
                warnings.append(
                    f"arc '{name}': completed node '{nid}' out of order "
                    f"(frontier is '{frontier.get('id')}') — 跳步?")
            nd["status"] = "done"
            nd["completed_chapter"] = chapter
            ledger_append(ws, "arcs", name, {
                "chapter": chapter, "type": "node_completed", "node": str(nid)})
        if up.get("notes"):
            ledger_append(ws, "arcs", name, {
                "chapter": chapter, "type": "note", "detail": up["notes"]})
            a["latest_note"] = {"chapter": chapter, "note": up["notes"]}
        if a.get("nodes") and arc_frontier(a) is None \
                and a.get("status") != "completed":
            a["status"] = "completed"
            a["end_chapter"] = chapter
    dump_yaml(path, arcs)
    return warnings


# ── Full replay (genesis bible + journals → current state + ledger) ─────────

# Everything a replay REBUILDS. Shared by the writing bench's replay guard and
# the genesis-mode ledger migration, so the two are identical by construction.
REPLAY_MANAGED = ("novel/bible/characters", "novel/bible/world.yaml",
                  "novel/bible/threads.yaml", "novel/bible/arcs.yaml",
                  "novel/state/index.yaml", "novel/state/digest.md",
                  "novel/ledger")


def replay_chapter(ws, n: int, rec: dict) -> list[str]:
    """Book one historic journal exactly as apply_state step 2 does."""
    validate_events(ws, rec.get("events", []))
    warnings = apply_events(ws, rec.get("events", []), n)
    warnings += log_appearances(ws, rec.get("appearances", []), n)
    warnings += apply_thread_updates(ws, rec.get("thread_updates", []), n)
    warnings += apply_arc_updates(ws, rec.get("arc_updates", []), n)
    return warnings


# ── Digest / index (derived state) ───────────────────────────────────────────

RECENT_FULL = 10  # last N chapter summaries kept verbatim in the digest


def rebuild_digest(ws) -> None:
    """digest.md — the NARRATIVE recap: last RECENT_FULL summaries verbatim.

    Bounded on purpose (the one prompt block that used to grow O(chapters)).
    Older chapters' one-liners were dropped: their durable consequences
    already live in the state balances (初始→现在 on cards/settings, thread
    registry, node frontier), and "which chapter did X happen in" is the
    reverse index's job (state/index.yaml, searchable, machine-built from
    events.yaml) — not a prose list's.
    """
    done = written_chapters(ws)
    recent = done[-RECENT_FULL:]
    lines: list[str] = ["# 前情摘要（自动生成；更早章节查 novel/state/index.yaml "
                        "的反向索引 + novel/chapters/chNNNN/）", ""]
    if recent:
        lines.append("## 最近章节（完整摘要）")
        for n in recent:
            summ = chapter_dir(ws, n) / "summary.md"
            lines.append(f"### 第{n}章")
            if summ.is_file():
                lines.append(summ.read_text(encoding="utf-8").strip())
            lines.append("")
    state_dir(ws).mkdir(parents=True, exist_ok=True)
    (state_dir(ws) / "digest.md").write_text("\n".join(lines), encoding="utf-8")


def rebuild_index(ws) -> dict:
    """Derived aggregates — never authoritative, cheap to recompute.

    Includes the REVERSE index (anchor points): entity → chapters, plus one
    anchor row per chapter (characters/locations/nodes/threads + one-line
    summary), all machine-built from the per-chapter journals. This is what
    makes the file ledger NAVIGABLE for an agent with only read/search:
    the forward view answers "他还活着吗", the reverse view answers "王老在
    哪几章出现过/蜂巢发生过什么" — locate here (O(1)), then read the k
    matching chapters' events.yaml/summary.md on demand (O(k))."""
    characters = load_characters(ws)
    threads = load_yaml(bible_dir(ws) / "threads.yaml", []) or []
    done = written_chapters(ws)
    arcs = load_yaml(bible_dir(ws) / "arcs.yaml", []) or []

    by_character: dict[str, list[int]] = {}
    by_location: dict[str, list[int]] = {}
    by_thread: dict[str, list[int]] = {}
    by_node: dict[str, list[int]] = {}
    chapter_anchors: dict[int, dict] = {}
    for n in done:
        ev = load_yaml(chapter_dir(ws, n) / "events.yaml", {}) or {}
        names = [str(a.get("name")) for a in (ev.get("appearances") or [])
                 if a.get("name")]
        locs = [str(loc) for loc in (ev.get("locations") or []) if loc]
        tnames = [str(t.get("name")) for t in (ev.get("thread_updates") or [])
                  if t.get("name")]
        nodes = [str(nd) for a in (ev.get("arc_updates") or [])
                 for nd in (a.get("nodes_completed") or [])]
        for nm in names:
            by_character.setdefault(nm, []).append(n)
        for loc in locs:
            by_location.setdefault(loc, []).append(n)
        for tn in tnames:
            by_thread.setdefault(tn, []).append(n)
        for nd in nodes:
            by_node.setdefault(nd, []).append(n)
        first = ""
        summ = chapter_dir(ws, n) / "summary.md"
        if summ.is_file():
            for ln in summ.read_text(encoding="utf-8").splitlines():
                if ln.strip() and not ln.startswith("#"):
                    first = ln.strip()
                    break
        chapter_anchors[n] = {
            "title": str(ev.get("title") or ""),
            "characters": names, "locations": locs,
            "threads": tnames, "nodes_completed": nodes,
            "summary": first,
        }

    index = {
        "chapters_written": len(done),
        "last_chapter": done[-1] if done else 0,
        "next_chapter": (done[-1] + 1) if done else 1,
        "open_threads": [t.get("name") for t in threads
                         if t.get("status", "open") == "open"],
        "arc_frontiers": {
            str(a.get("name")): (arc_frontier(a) or {}).get("id")
            for a in arcs if a.get("status", "active") == "active"
        },
        "characters": {
            name: {"status": card.get("status", "alive"),
                   "last_appearance": card.get("last_appearance")}
            for name, card in characters.items()
        },
        # Reverse index — entity → chapters (anchor points for search)
        "by_character": by_character,
        "by_location": by_location,
        "by_thread": by_thread,
        "by_node": by_node,
        # Per-chapter anchor rows (章号 → 人物/地点/节点/伏笔/单行摘要)
        "chapters": chapter_anchors,
    }
    dump_yaml(state_dir(ws) / "index.yaml", index)
    return index


# ── Reconcile (double-entry audit) ───────────────────────────────────────────

def reconcile(ws) -> list[str]:
    """Replay all chapters' events over the genesis BASELINE (the
    ``novel-genesis`` git tag — no duplicated snapshot dir, git is the history);
    diff character balances against the live bible. Drift = state changed
    outside the journal.
    """
    baseline = genesis_characters(ws)
    if baseline is None:
        return [f"reconcile skipped: no genesis baseline (git tag '{GENESIS_TAG}' "
                "missing — non-git novel?)"]
    replayed: dict[str, dict] = {n: copy.deepcopy(c) for n, c in baseline.items()}

    for n in written_chapters(ws):
        ev_path = chapter_dir(ws, n) / "events.yaml"
        rec = load_yaml(ev_path, {}) or {}
        for ev in rec.get("events") or []:
            if ev.get("entity_type") not in ("character", "protagonist"):
                continue
            name = str(ev.get("entity_name") or "")
            if ev.get("entity_type") == "protagonist" and name not in replayed:
                name = _find_protagonist(replayed) or name   # same alias rule as apply_events
            if name not in replayed:
                if ev.get("create"):
                    replayed[name] = {"name": name, "status": "alive"}
                else:
                    continue  # already reported at apply time
            for k, v in (ev.get("changes") or {}).items():
                if v is None:
                    replayed[name].pop(k, None)
                else:
                    replayed[name][k] = v

    drift: list[str] = []
    live = load_characters(ws)
    tracked = ("status", "power_level", "tier")
    for name, expect in replayed.items():
        actual = live.get(name)
        if actual is None:
            drift.append(f"reconcile: character '{name}' in journal but missing from bible")
            continue
        for field in tracked:
            if field in expect and expect.get(field) != actual.get(field):
                drift.append(
                    f"reconcile: '{name}.{field}' journal says "
                    f"{expect.get(field)!r} but bible has {actual.get(field)!r}")
    for name in live:
        if name not in replayed:
            drift.append(
                f"reconcile: character '{name}' in bible but absent from genesis+journal "
                "(edited by hand?)")
    return drift


# ── 去AI味 / meta-marker lint material (shared by continuity_check) ──────────

# High-frequency AI-isms (NWS 铁律 + slop research). Density-gated, not any-hit —
# 仿佛/宛如 are legitimate words at low frequency.
BANNED_PHRASES = [
    "不禁", "仿佛", "宛如", "映入眼帘", "只见", "脸色一变", "嘴角微扬",
    "嘴角上扬", "心中暗道", "目光如炬", "眼中闪过一丝", "空气仿佛凝固",
    "注定是一个不平凡", "未来的路还很长", "前途无量", "挥之不去",
]

META_MARKERS = ["[说明]", "TODO", "（待补充）", "（此处", "[待", "<!--"]


# ── Per-book style config (bible/style.yaml) ─────────────────────────────────
#
# The global BANNED_PHRASES list above catches generic AI-isms; a book also
# grows ITS OWN tics (live: 「没平」 four chapters running). Those are per book,
# so they live in the bible (style.yaml, or pacing.yaml's ``style:`` block):
#
#   narration_tics:            # 叙述口癖黑名单（text 字面 / pattern 正则）
#     - {text: "没平", max_per_chapter: 1}
#     - {pattern: "走到.{1,3}，走到.{1,3}，走到", max_per_chapter: 1}
#   extra_banned_phrases: []   # 并入全局套话表做密度统计
#   repeat_window: 3           # 同一口癖/高频短语连续 N 章出现 → 警告
#   max_speakers_per_scene: 3  # 章纲/写作约定（机检只做提示）
#
# Character catchphrase caps come from each card's voice.catchphrases.

def load_style(ws) -> dict:
    """bible/style.yaml, or the ``style:`` block of pacing.yaml (the design
    step writes it there so scaffold needs no new file); style.yaml wins."""
    pacing = load_yaml(bible_dir(ws) / "pacing.yaml", {}) or {}
    style = dict(pacing.get("style") or {}) if isinstance(pacing, dict) else {}
    style.update(load_yaml(bible_dir(ws) / "style.yaml", {}) or {})
    return style
