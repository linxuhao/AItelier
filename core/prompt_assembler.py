# core/prompt_assembler.py
# [说明] DPE 提示词组装器。替代原始 read_inbox() 的文件全量拼接，
#        转为结构化组装：项目设计 + 任务卡片 + 工具定义 + 目录树自动注入。
#        Agent 通过工具按需探索 project/，而非被动接收全量上下文。
#        目录树自动注入确保 Agent 知道确切的文件名，避免浪费工具轮次猜测。

import datetime
import json
import logging
import re
from pathlib import Path
from typing import Optional
from skillflow.source_visibility import iter_visible_source_paths
from core.workspace_manager import DPE_GRAPH_NAME, TASK_STEP_SEQUENCE, PROJECT_STEP_SEQUENCE, STEP_SEQUENCE

logger = logging.getLogger(__name__)

# Per-entry budget for [Pre-resolved Context], counted in LINES (not chars) so a
# truncation can name the exact line the agent must resume from — skillflow's
# `read` tool pages by 0-based start_line/end_line, so the cut is recoverable
# instead of terminal.
#
# This was a flat 6000-CHAR clip, which silently destroyed deliberately-assembled
# context: novel_chapter's probe bundle (the whole bible, 578 lines) was cut at
# line 267, taking the world rules (模拟器插入时序), every character card, the plot
# frontier and the 伏笔 sections with it. The outliner then invented lore that
# contradicted the bible — and burned 13 read turns trying to compensate. DPE's
# sota/design docs were being clipped at ~200 lines by the same rule.
#
# 1500 lines comfortably fits a full bible/design doc whole (the point of a
# pre-assembled bundle is that the agent does NOT have to go fetch it), while
# still bounding genuinely runaway content.
MAX_CONTEXT_LINES = 1500

# The file-boundary marker inside a multi-file context entry, emitted by
# skillflow (`context._FILE_MARKER`) and by this module.
#
# EXPLICIT, not inferred. A bare `### <relpath>` is valid markdown, so it cannot
# be told apart from a section heading in the CONTENT of the files being
# concatenated, and every rule for guessing picks one failure mode over the
# other. Both were live here: requiring an extension made `### Dockerfile`
# invisible — its content folded into the previous file, which was then reported
# at the wrong length and possibly mislabelled whole — while accepting any bare
# word made `### Notes` invent a file that does not exist and split a real one.
# The token removes the question instead of answering it; `### v1.2`,
# `### 记录`, `### Overview` and `### Dockerfile` all land correctly with no
# rule about extensions, character sets or known filenames.
_FILE_HEADER_RE = re.compile(r"^###\s+FILE:\s+(\S.*?)\s*$")


def _check_emitter_agrees() -> str:
    """Say so at import if the installed skillflow emits a different marker.

    This regex is one half of a CROSS-REPO contract; skillflow writes the other.
    They desynced once — AItelier parsing `FILE:` while the container still ran
    1.5.42's bare `### <relpath>` — and the symptom was silence: `heads` came
    back empty, every multi-file bundle fell into the single-file branch, and
    files were dropped whole with no manifest row naming them. Nothing logged,
    nothing failed; the architect simply never saw half its design docs.

    The pin (`skillflow-py>=1.5.43`) stops that arriving through pip. What it
    does not stop is the dev-loop override CLAUDE.md documents — a
    `pip install --force-reinstall` of an older wheel into the running
    container — which is precisely how the skew happened. So: check, log, and
    never raise. A hard failure at import would take the whole server down over
    a degradation, which is the wrong trade in the other direction.
    """
    try:
        from skillflow.context import _FILE_MARKER
    except Exception:                                        # noqa: BLE001
        return ""      # old skillflow, or none — the pin is the real guard
    if _FILE_HEADER_RE.match(f"{_FILE_MARKER}x.md"):
        return ""
    msg = (f"skillflow emits file markers as {_FILE_MARKER!r}, which this "
           f"parser does not accept — multi-file context entries will be "
           f"clipped WITHOUT a manifest and dropped files will not be named. "
           f"Upgrade skillflow to >=1.5.43.")
    logger.error("%s", msg)
    return msg


_EMITTER_SKEW = _check_emitter_agrees()


# Tool definitions are handled by skillflow — injected via _tool_schemas and
# native function calling.  No hardcoded tool descriptions in prompts.


# [Workspace Layout] — SF-10: static, project-global boilerplate. Identical for
# every step, so it lives in the shared system preamble (build_shared_preamble)
# to land in the cacheable prefix rather than being re-billed per step.
WORKSPACE_LAYOUT = (
    "[Workspace Layout]\n"
    "Each output tool declares its destination.\n"
    "**Code**: use repo-relative paths in this run's worktree. "
    "Read, search, semantic search and tests use that same worktree, including current edits. "
    "Delivery requires validation and review.\n"
    "**Artifacts**: plans, task cards, verdicts and reports belong in step output folders. "
    "Each revision must contain the complete required artifact set; with carry_forward, "
    "unchanged artifacts are preserved automatically. "
    "Use an explicit step source to read another step's artifacts.\n"
    "Code steps publish change receipts as artifacts. Read their source files from the worktree."
)



# Language instruction map: lang code → instruction block injected
# into agent prompts so agents produce output in the user's language.
# Used by both PromptAssembler and MetaAgent.
_LANG_INSTRUCTIONS: dict[str, str] = {
    "en": (
        "[Language]\n"
        "You MUST respond in English. "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in English."
    ),
    "zh-CN": (
        "[Language]\n"
        "You MUST respond in Simplified Chinese (简体中文). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in Simplified Chinese."
    ),
    "zh-TW": (
        "[Language]\n"
        "You MUST respond in Traditional Chinese (繁體中文). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in Traditional Chinese."
    ),
    "ja": (
        "[Language]\n"
        "You MUST respond in Japanese (日本語). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in Japanese."
    ),
    "ko": (
        "[Language]\n"
        "You MUST respond in Korean (한국어). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in Korean."
    ),
    "fr": (
        "[Language]\n"
        "You MUST respond in French (Français). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in French."
    ),
    "de": (
        "[Language]\n"
        "You MUST respond in German (Deutsch). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in German."
    ),
    "es": (
        "[Language]\n"
        "You MUST respond in Spanish (Español). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in Spanish."
    ),
    "pt": (
        "[Language]\n"
        "You MUST respond in Portuguese (Português). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in Portuguese."
    ),
    "ru": (
        "[Language]\n"
        "You MUST respond in Russian (Русский). "
        "All text, code comments, checkpoint messages, project briefs, "
        "and UI strings MUST be in Russian."
    ),
}


def build_language_instruction(user_lang: str | None) -> str:
    """Build a [Language] instruction block from a lang code.

    When user_lang is None (no preference set), defaults to English
    so agents never fall back to the template's language.
    """
    if not user_lang:
        user_lang = "en"
    if user_lang in _LANG_INSTRUCTIONS:
        return _LANG_INSTRUCTIONS[user_lang]
    prefix = user_lang.split("-")[0].lower()
    for code, instruction in _LANG_INSTRUCTIONS.items():
        if code.split("-")[0].lower() == prefix:
            return instruction
    return (
        f"[Language]\n"
        f"The user prefers responses in '{user_lang}'. "
        f"All text, code comments, checkpoint messages, and UI strings "
        f"SHOULD be in this language."
    )



def build_today_block(now: datetime.datetime | None = None) -> str:
    """The one fact a stateless agent cannot derive and will otherwise invent.

    Nothing in the assembled prompt used to carry a date, yet the templates ask
    agents to DATE what they write: ``design/99_changelog.md`` is a dated table
    (``templates/game_designer.md`` tells the designer to append a row to it),
    and delivery notes carry a date in their heading.

    Measured on jinyong-assets, 2026-08-27: the last three changelog rows were
    dated 2026-08-28, 2026-08-29 and 2026-08-29, and a ``final/delivery_notes.md``
    section heading read 2026-08-29 — every one of them in the FUTURE, because
    each round extrapolated from the row above it instead of knowing the day.
    Host, container and sidecar clocks all agreed; the date simply never reached
    the model.

    A project record that drifts forward is worse than one with no dates at all:
    it still reads as authoritative, and reconstructing "what did we know when"
    from it silently produces the wrong answer.

    Lives in the VOLATILE suffix, never in ``build_shared_preamble``: that
    preamble is a byte-identical cross-step KV-cache prefix, and a date would
    invalidate it once a day for every project in flight.
    """
    stamp = now or datetime.datetime.now()
    day = stamp.strftime("%Y-%m-%d")
    # Named, not implied. This host runs UTC, and so does every other timestamp
    # the system writes (git commit dates, DB rows, the scheduler tick log), so
    # a record dated here lines up with all of them. A reader whose own clock is
    # ahead of UTC -- a late-evening round in Europe crosses midnight local while
    # the server is still on the previous day -- would otherwise read the row as
    # a day behind and "correct" it, re-introducing exactly the drift this block
    # exists to stop.
    zone = stamp.astimezone().strftime("%Z") or "UTC"
    return (
        "[Today]\n"
        f"The current date is {day} ({zone}, the clock every timestamp in this "
        f"system uses). Use exactly this date whenever you write "
        "one (changelog rows, delivery notes, decision records, design docs). "
        "Do NOT infer a date from a neighbouring entry, a filename, an example "
        "or a prior round — those are other days, and copying them forward is "
        "how a project record ends up dated in the future.")

# ── The step's mutation vocabulary — ONE definition, two consumers ───────────
#
# `PipelineEngine` imports this to decide which calls are writes; this module
# uses it to decide which tools to TELL the agent about. They were separately
# implemented as `name.startswith(("write_", "create_", "append_")) or name ==
# "write"`, which silently excludes `create` and `edit` — the two mutators
# skillflow injects into every `mode: write` step.
#
# The consequence was not a missing line in a list. For a `mode: write` step
# WITHOUT `allow_full_write` the schemas are
# [read_file, create, edit, finish_step, read, search, list], so that filter
# returned NOTHING and the entire "[Output Delivery — REQUIRED]" section was
# skipped: the agent was never told it could write at all, never shown a tool
# name, never shown a parameter list. It guessed — and produced eight different
# envelope shapes across one investigation, every one reported back as "you
# wrote nothing". Meanwhile the one tool a lucky step WAS told about carried the
# advice "Prefer 'edit' for existing files", recommending a tool the prompt did
# not document.
GENERIC_MUTATORS = ("write", "create", "edit", "apply_patch")
SLOT_MUTATOR_PREFIXES = ("write_", "create_", "append_", "edit_")


def is_mutation_tool(name: str, tool_schemas=None) -> bool:
    """Would calling `name` write a file in this step?

    Membership in the step's own schemas is required when they are supplied, so
    an invented name is never advertised or executed.
    """
    if not name:
        return False
    if tool_schemas is not None and name not in tool_schemas:
        return False
    return name in GENERIC_MUTATORS or name.startswith(SLOT_MUTATOR_PREFIXES)


def _tool_signature(name: str, parameters: dict) -> str:
    """Render the canonical call shape while the JSON below retains aliases."""
    if name == "edit":
        return "edit(file, old_str, new_str)"
    return f"{name}({', '.join(parameters)})"


class PromptAssembler:
    """
    组装结构化的 Agent 提示词。
    替代原有 read_inbox() 的原始文件拼接方式。
    """

    def __init__(self, aitelier_root: Optional[Path] = None,
                 repo_type: str = "new", user_lang: str | None = None):
        """
        :param aitelier_root: AItelier 项目根目录，用于定位 project/ 设计文档。
                             None 则使用当前工作目录。
        :param repo_type: 项目仓库类型 ("new"/"existing"/"clone")，
                          用于决定是否注入工具定义和目录树。
        :param user_lang: User's preferred language (e.g. "zh-CN"),
                          injected as a [Language] block at the top of prompts.
        """
        self.aitelier_root = aitelier_root or Path.cwd()
        self._repo_type = repo_type
        self._user_lang = user_lang

    @staticmethod
    def _is_checker(write_tools, step_id: str = "") -> bool:
        """Whether a step is a CHECKER (reviewer/verifier) vs a MAKER, for
        role-aware output-delivery framing. Reviewers are identified
        structurally (step_id ends in ``_review``); other checkers (e.g. the
        final verifier, step "5") by having only verdict/report write tools.

        NOTE: an explicit per-step role flag would be more robust than the
        tool-name substring fallback — deferred; no current step is
        misclassified.
        """
        if step_id and step_id.endswith("_review"):
            return True
        return bool(write_tools) and all(
            ("verdict" in t or "report" in t) for t in write_tools
        )

    def assemble(self, step_id: str, project_path: Path,
                 task_card: str = "", feedback: str = "",
                 task_id: int | None = None, code_path: Path = None,
                 resolved_context: dict | None = None,
                 tool_schemas: dict | None = None,
                 *, native: bool = False,
                 hoist_globals: bool = False,
                 hoist_design: bool = False,
                 user_lang: str | None = None) -> str:
        """
        组装完整的 Agent 提示词。

        :param step_id: 当前步骤 ID
        :param project_path: DPS workspace 根路径
        :param task_card: 任务卡片内容 (deprecated, Inbox removed)
        :param feedback: Red Agent 反馈 (重试时非空)
        :param task_id: Optional task ID — if set, inject project planning context
        :param code_path: Project 代码仓库路径; None = 这个 run 没有代码仓库
        :param resolved_context: skillflow-resolved context (name→content map)
        :param tool_schemas: skillflow-provided merged tool schemas dict
        :param native: If True, use native-friendly output rules (no JSON format enforcement)
        :param user_lang: User's preferred language (e.g. "zh-CN"), injected as a [Language] block
        :return: 结构化提示词字符串
        """
        # `code_path is None` means "this run declares no code repository"
        # (WorkspaceManager.get_code_path). Passed through untouched; the tree
        # builder omits the repo block entirely.
        #
        # The `if code_path is None: code_path = project_path` that stood here
        # was removed rather than fixed. It never ran: until `get_code_path`
        # learned the None answer — in this same body of work — it ended in
        # `mkdir` + `return code_path` and could not return None, and the only
        # caller (`core/dpe_pipeline.py`) passes exactly that. So this is an
        # unreachable fallback deleted before the newly-created None path could
        # reach it, NOT a bug anyone observed. Had it stayed, it would have
        # substituted the DPS WORKSPACE for the repo and rendered the run's own
        # step directories under `_build_workspace_tree`'s "# repo root (write
        # paths are relative to here…)" heading.

        sections = [""]

        # [Output Delivery] — native tool-calling mode: output is ONLY persisted
        # when the agent CALLS a write tool. Some models (e.g. deepseek) tend to
        # paste the file contents as a JSON object / Markdown in their reply
        # instead of calling the tool; that text is discarded and the step fails
        # validation. Make the contract explicit so the agent uses the tools.
        if native:
            write_tools = sorted(
                n for n in (tool_schemas or {}) if is_mutation_tool(n, tool_schemas)
            )
            if write_tools:
                tool_list = ", ".join(f"`{t}`" for t in write_tools)
                # Role-aware framing: a CHECKER step (reviewer/verifier) only
                # writes a verdict/report — telling it to "produce every output
                # file" pulls it toward authoring/implementing.
                is_checker = self._is_checker(write_tools, step_id)
                if is_checker:
                    delivery = (
                        "[Output Delivery — REQUIRED]\n"
                        "You are in native tool-calling mode. You are a CHECKER "
                        "step: assess the work, then record your judgment by "
                        f"CALLING the matching tool ({tool_list}). Do NOT modify "
                        "project files, write code, or author documentation — "
                        "only emit your verdict/report via the tool. Anything not "
                        "written via a tool call is discarded and the step will "
                        "fail validation. The step is complete only once you have "
                        "called the tool(s) for all required outputs."
                    )
                else:
                    delivery = (
                        "[Output Delivery — REQUIRED]\n"
                        "You are in native tool-calling mode. Produce every output "
                        f"file by CALLING the matching write tool ({tool_list}). "
                        "Do NOT paste file contents as text, Markdown, or a JSON "
                        "object in your reply — anything not written via a tool call "
                        "is discarded and the step will fail validation. The step is "
                        "complete only once you have called the write tool(s) for all "
                        "required files."
                    )
                    edit_tools = sorted(
                        n for n in (tool_schemas or {})
                        if n.startswith("edit_") or n == "edit"
                    )
                    if edit_tools:
                        edit_list = ", ".join(f"`{t}`" for t in edit_tools)
                        delivery += (
                            "\nWhen REVISING a previous version (reviewer/user "
                            f"feedback in context), PREFER the edit tool(s) ({edit_list}): "
                            "change exactly the flagged spots — the unflagged rest "
                            "is carried through verbatim. Rewriting the whole file "
                            "from memory silently corrupts parts nobody complained "
                            "about. Full-file writes are for authoring from scratch "
                            "or when feedback demands a restructure."
                        )
                        if "read" in (tool_schemas or {}):
                            delivery += (
                                "\nIf an edit returns an `old_str`-not-found or "
                                "does-not-match error, preserve that first failure and "
                                "do not retry the same text. Immediately call `read` "
                                "for the same path with `raw=true, source=\"self\"`; "
                                "use its exact returned text to construct one new local "
                                "`old_str`, then retry the edit. Do not copy line numbers, "
                                "projections, compacted context, or recalled summaries "
                                "into `old_str`. Do not use fuzzy matching and do not "
                                "rewrite the whole file. A raw read is the current staging "
                                "candidate, so untouched bytes remain carried forward. "
                                "Keep recovery bounded: page a large file with "
                                "`start_line`/`end_line` around the target. If a tool result "
                                "is projected behind an `_aitelier_compacted` marker, call "
                                "`recall_observation` with its shown `sha256` and a narrow "
                                "`grep` or `start`/`end` range (at most 16K characters); "
                                "do not rerun the broad tool or request a whole-file rewrite."
                            )
                if "write" in write_tools:
                    # AT-9: pin one canonical root for the generic write(file, …).
                    delivery += (
                        "\nUse the output tool's declared destination as the root for its "
                        "relative file paths (e.g. `strkit/core.py`, `tests/test_core.py`). "
                        "Keep the exact path required by the task for each file."
                    )
                sections.append(delivery)
        else:
            # JSON mode has no native tool-schema channel. Show the complete
            # claim's catalog, not only file mutators: capability and read tools
            # are callable too, and hiding them contradicts their briefings.
            if tool_schemas:
                tool_lines = []
                for name, schema in sorted(tool_schemas.items()):
                    params = schema.get("parameters", {})
                    tool_lines.append(
                        f"  - `{_tool_signature(name, params)}` — "
                        f"{schema.get('description', '')}\n"
                        f"    Parameters: {json.dumps(params, ensure_ascii=False)}")
                sections.append(
                    "[Granted Tools — JSON mode]\n"
                    "These are the tools granted to this step. Call only names "
                    "in this catalog, using their parameter types and required "
                    "fields. To call a tool, return a JSON object:\n"
                    '{"thoughts": "...", "actions": [{"tool": "<tool_name>", '
                    '"params": {}}]}\n'
                    + "\n".join(tool_lines))

            # [Output Delivery — JSON mode]
            # This is the ORIGINAL delivery path; native mode (above) was added later.
            # Regression fix: after the stepflow migration (04d7074), JSON-mode prompts
            # lost their tool definitions — only native mode got them back (26c7f6c).
            # Tell the LLM what write tools exist, what files they produce, and the
            # JSON format to use (actions + files dict).
            write_tools = sorted(
                n for n in (tool_schemas or {}) if is_mutation_tool(n, tool_schemas)
            )
            if write_tools:
                tool_lines = []
                for t in write_tools:
                    schema = (tool_schemas or {}).get(t, {})
                    desc = schema.get("description", "")
                    params = schema.get("parameters", {})
                    # The catalog above retains the complete JSON schema. Here
                    # show the canonical call: `edit` has four interchangeable
                    # path keys, and displaying all four as positional-looking
                    # arguments teaches the invalid combine-aliases call.
                    tool_lines.append(f"  - `{_tool_signature(t, params)}` — {desc}")
                tool_list_block = "\n".join(tool_lines)
                # Build a params example from the tool with the most parameters,
                # so the LLM sees the full required shape (including id, file etc.).
                example_tool = max(write_tools, key=lambda t: len(
                    (tool_schemas or {}).get(t, {}).get("parameters", {})
                ))
                example_schema = (tool_schemas or {}).get(example_tool, {})
                example_params = example_schema.get("parameters", {})
                example_keys = (
                    ("file", "old_str", "new_str")
                    if example_tool == "edit"
                    else tuple(example_params)
                )
                example_params_json = ", ".join(
                    f'"{k}": "<{k}>"' for k in example_keys
                )
                delivery = (
                    "[Output Delivery — REQUIRED]\n"
                    "You are in JSON tool-calling mode. Produce output by writing "
                    "your response as a JSON object. Use ONE of these patterns:\n\n"
                    "Pattern A — write via actions:\n"
                    '{"thoughts": "...", '
                    '"actions": [{"tool": "<write_tool_name>", '
                    f'"params": {{{example_params_json}}}}}]}}\n\n'
                    "Pattern B — write via files shortcut:\n"
                    '{"thoughts": "...", '
                    '"files": {"<output_filename>": "<file content here>"}}\n\n'
                    "Available write tools (each writes a specific output file):\n"
                    f"{tool_list_block}\n\n"
                    "For actions, use only names in the Granted Tools catalog. "
                    "Include ALL required parameters shown in the tool signatures. "
                    "For `edit`, use canonical `file`; `file_path`, `filename`, and "
                    "`path` are accepted path aliases, but pass exactly ONE path "
                    "argument and never combine aliases. `old_str` and `new_str` "
                    "are always required (an empty `new_str` means deletion). "
                    "Do NOT wrap the JSON in markdown code fences. "
                    "The step is complete only once you have written ALL required "
                    "output files."
                )
                if "apply_patch" in write_tools:
                    example = {"thoughts": "...", "actions": [{
                        "tool": "apply_patch", "params": {"patch":
                            "*** Begin Patch\n*** Add File: new.py\n+x = 1\n*** End Patch"}}]}
                    delivery = (
                        "[Output Delivery — REQUIRED]\n"
                        "Use JSON actions with the granted apply_patch tool. "
                        "Do not use a whole-file files shortcut. Add/Delete use the "
                        "strict patch format; to change an existing file, prefer "
                        "`references` — quote the `sha` from that file's `read` "
                        "citation and send only the new text.\n"
                        + json.dumps(example, ensure_ascii=False)
                        + "\nAvailable code editing tools:\n" + tool_list_block
                        + "\nOn partial I/O failure, reread reported changed paths "
                        "and repair the remainder; do not replay the original batch. "
                        "Finish only after the requested changes and checks are complete.")
                # Role-aware: a checker (reviewer/verifier) shouldn't be nudged
                # toward authoring/implementing.
                if self._is_checker(write_tools, step_id):
                    delivery += (
                        "\nNOTE: You are a CHECKER step — only emit your "
                        "verdict/report via the tool above; do NOT modify project "
                        "files, write code, or author documentation."
                    )
                sections.append(delivery)

        # [Workspace Layout] — static boilerplate. When hoist_globals is set the
        # caller has placed it (and the brief) in the shared system preamble, so
        # skip it here to avoid duplication.
        if not hoist_globals:
            sections.append(WORKSPACE_LAYOUT)

        # ── STABLE PREFIX ────────────────────────────────────────────────
        # Prompt-cache ordering (Phase 1): emit the large, slow-changing blocks
        # FIRST so they form a byte-identical prefix that the provider KV cache
        # reuses across the N per-task loop steps (t_plan/t_impl/t_verify all
        # share the same brief + design). Volatile blocks (resolved context,
        # directory tree, feedback) go AFTER so they never poison the prefix.

        # [Project Brief] — inject for all steps except verification (handled below).
        # Skipped when hoist_globals: the brief is in the shared system preamble.
        if step_id not in ("t_verify", "5") and not hoist_globals:
            brief = self._load_project_brief(project_path)
            if brief:
                sections.append(f"[Project Brief]\n{brief}")
            # [Project Spec] — the verbatim requirements, un-truncated and placed
            # in the stable prefix next to the brief (NOT routed through the
            # 6000-char-clipped resolved-context block) so detailed rules survive.
            spec = self._load_project_spec(project_path)
            if spec:
                sections.append(f"[Project Spec — verbatim requirements]\n{spec}")

        # NOTE: the per-step `[Project Design]` code dump was removed. It eagerly
        # scanned the whole code repo (code_path.rglob) and pasted every file's
        # full content into every step — redundant with the skillflow context
        # system (every agent step declares `{ from: "repository" }`, served
        # lazily via the directory tree + read_file/list_tree tools), and
        # unbounded on existing projects (it ballooned the meta `intent_detect`
        # prompt to ~4 MB). The bounded, cache-stable design block lives in
        # build_shared_preamble (_load_fixed_step_docs) for configs that opt in.

        # [Verification Context] — inject brief + goals for verifier steps
        if step_id in ("t_verify", "5"):
            brief = self._load_project_brief(project_path)
            if brief:
                sections.append(f"[Project Brief - for Verification]\n{brief}")
            spec = self._load_project_spec(project_path)
            if spec:
                sections.append(f"[Project Spec — verbatim requirements]\n{spec}")
            # step1_goals.json is delivered to the verifier via skillflow's
            # declared cross-config context (configs/dpe_default.yaml step "5":
            # {config: meta_conversation, step: finalize, output: step1_goals.json}),
            # rendered in the [Pre-resolved Context] block below — no host-side
            # path read (the old dpe_default_v2/1/ copy was wiped by step-1
            # promotion before this ran).

        # ── VOLATILE SUFFIX ──────────────────────────────────────────────

        # [Today] — see build_today_block: agents are asked to date what they
        # write and were never told the date, so they invented one (and invented
        # it forward). Deliberately here and not in the cached preamble.
        sections.append(build_today_block())

        # [Pre-resolved Context] — context resolved by skillflow from graph specs
        # Includes cross-config reads, step outputs, and tool outputs (e.g. dir_tree).
        # Provided "for free" so the agent doesn't need to spend tool turns exploring.
        if resolved_context:
            ctx_parts = []
            for label, content in resolved_context.items():
                content = self._clip_context_entry(label, content, step_id)
                ctx_parts.append(f"### {label}\n{content}")
            if ctx_parts:
                sections.append("[Pre-resolved Context]\n" + "\n\n".join(ctx_parts))

        # [Workspace Directory Tree]
        tree = self._build_workspace_tree(project_path, step_id, code_path=code_path)
        if tree:
            sections.append(f"[Workspace Directory Tree]\n{tree}")

        # [Previous Feedback] — 重试时的 Red Agent 反馈
        if feedback:
            sections.append(f"[Previous Feedback — MUST FIX]\n{feedback}")

        # [User Rejection History] — accumulated user checkpoint rejections
        rejection_history = self._load_user_rejection_history(project_path, step_id)
        if rejection_history:
            sections.append(rejection_history)

        # [Language Instruction] — NOT appended anywhere in the system/preamble
        # side. It is injected ONCE by the caller (dpe_pipeline.py) at the very
        # end of the USER message (after the [Turn Budget] block), so it is the
        # absolute last content the model reads — maximal recency-weighted
        # language override — while keeping the cached system prefix (preamble +
        # template) fully language-independent.

        return "\n\n".join(sections)

    def build_shared_preamble(self, project_path: Path, code_path: Path = None,
                              *, graph_name: str,
                              preamble_steps: list[str] | None = None,
                              include_design: bool = False) -> str:
        """Build the byte-identical, project-global system preamble (F1/F2).

        Placed at the FRONT of the system message for steps of a config that
        opts in (``x-aitelier.preamble_steps``), so the provider KV cache reuses
        it across steps. Contains only content identical across a project's
        steps: the static workspace-layout boilerplate, the project brief, and
        (when include_design) the FIXED outputs of ``preamble_steps`` — never the
        growing code repo, which would make the block volatile.

        Fully config-driven: ``graph_name`` and ``preamble_steps`` come from the
        host config registry, so any pipeline (not just DPE) can opt in.
        """
        # NOTE: the preamble is deliberately LANGUAGE-INDEPENDENT. The user's
        # [Language] preference is injected once at the tail of the user message
        # by the caller, never here — so this expensive, cross-step cached prefix
        # stays byte-identical even when the user switches language mid-project.
        parts = [WORKSPACE_LAYOUT]
        brief = self._load_project_brief(project_path)
        if brief:
            parts.append(f"[Project Brief]\n{brief}")
        spec = self._load_project_spec(project_path)
        if spec:
            parts.append(f"[Project Spec — verbatim requirements]\n{spec}")
        if include_design and preamble_steps:
            design = self._load_fixed_step_docs(project_path, graph_name,
                                                preamble_steps)
            if design:
                parts.append(f"[Project Design]\n{design}")
        return "\n\n".join(parts)

    def _load_fixed_step_docs(self, project_path: Path, graph_name: str,
                              steps: list[str]) -> str:
        """Read the outputs of the given (stable) step ids for a config.

        These step outputs are fixed once their steps complete, so they stay
        byte-stable across all later steps (unlike the growing code repo, which
        agents read on demand via the directory tree + read_file/list_tree). No
        pipeline-specific step ids are hardcoded: the caller supplies them from
        config.
        """
        docs = []
        for step_key in steps:
            step_dir = project_path / graph_name / str(step_key)
            if not step_dir.is_dir():
                continue
            for f in sorted(step_dir.glob("*")):
                if not f.is_file() or f.name == "_snapshot.json" \
                        or f.name.startswith("instruction"):
                    continue
                try:
                    docs.append(
                        f"### FILE: {f.name}\n{f.read_text(encoding='utf-8')}")
                except Exception:
                    pass
        return "\n\n".join(docs)

    def _build_workspace_tree(self, project_path: Path, step_id: str,
                              for_red: bool = False, code_path: Path = None) -> str:
        """
        构建工作区目录树摘要，注入到 Agent 提示词中。
        让 Agent 看到确切的文件名，避免浪费工具轮次猜测。

        Green Agent: code repo + Inbox_{step_id}/ + {prev_step}/
        Red Agent:   code repo + {step_id}/

        :param project_path: DPS workspace 根路径
        :param step_id: 当前步骤 ID
        :param for_red: 是否为 Red Agent 构建
        :param code_path: Project 代码仓库路径; None = 这个 run 没有代码仓库,
            不渲染 repo 块。这里原本有一句 `code_path = project_path` 的回落,
            但在 `get_code_path` 学会返回 None 之前它永远走不到 (改动之前该函数
            以 mkdir + return 结尾), 所以是删掉一段死代码, 不是修一个出过事的
            bug —— 只是若留着, 新的 None 路径就会把 DPS workspace 挂在
            "# repo root" 标题下给 agent 看
        :return: 目录树字符串，为空则返回 ""
        """
        BLOCKED = {".git", ".zvec-grep", "__pycache__", ".venv", "node_modules", ".gitkeep", "_snapshot.json"}
        MAX_DEPTH = 3
        MAX_ENTRIES = 100

        def _tree_lines(directory: Path, label: str) -> list[str]:
            """生成单个目录的树形文本。"""
            if not directory.exists() or not directory.is_dir():
                return []
            entries = []
            count = 0
            for item in iter_visible_source_paths(directory):
                if count >= MAX_ENTRIES:
                    entries.append(f"  ... [truncated at {MAX_ENTRIES} entries]")
                    break
                rel = item.relative_to(directory)
                parts = rel.parts
                if len(parts) > MAX_DEPTH:
                    continue
                if any(p in BLOCKED for p in parts):
                    continue
                indent = "  " * len(parts)
                name = parts[-1]
                if item.is_dir():
                    entries.append(f"{indent}{name}/")
                else:
                    # No file size: it changes on every edit and would bust the
                    # prompt-cache prefix; the agent only needs the filename.
                    entries.append(f"{indent}{name}")
                count += 1
            if not entries:
                return []
            return [f"{label}/"] + [f"  {e}" for e in entries]

        trees = []

        # AT-9: the code-repo tree must be rooted at "." with a clarifying note,
        # NOT a bare "project/" label. Models read "project/" as a real directory
        # and mirror it into write paths (project/pkg/x.py alongside pkg/x.py),
        # producing duplicate/un-importable files. The repo root IS the write base.
        REPO_ROOT_NOTE = ("# repo root (write paths are relative to here, "
                          "e.g. strkit/core.py — do NOT prefix with project/):")

        def _repo_lines() -> list[str]:
            if code_path is None:
                return []          # the run declares no code repository
            lines = _tree_lines(code_path, ".")
            return ([REPO_ROOT_NOTE] + lines) if lines else []

        if for_red:
            # Red Agent: code repo tree + current step's output dir
            trees.extend(_repo_lines())
            lines = _tree_lines(project_path / DPE_GRAPH_NAME / step_id, f"Step_{step_id}")
            trees.extend(lines)
        else:
            # Green Agent: code repo tree + previous step's final output
            # (Inbox dirs are no longer created — skillflow deprecated them)
            trees.extend(_repo_lines())

            # Previous step's output dir for context
            try:
                if step_id in TASK_STEP_SEQUENCE:
                    seq = TASK_STEP_SEQUENCE
                elif step_id in PROJECT_STEP_SEQUENCE:
                    seq = PROJECT_STEP_SEQUENCE
                else:
                    seq = STEP_SEQUENCE  # legacy fallback
                idx = seq.index(step_id)
                if idx > 0:
                    prev_step = seq[idx - 1]
                    lines = _tree_lines(
                        project_path / DPE_GRAPH_NAME / prev_step,
                        f"Step_{prev_step}"
                    )
                    trees.extend(lines)
            except ValueError:
                pass

        return "\n".join(trees)

    def _load_project_spec(self, project_path: Path) -> str:
        """Load the verbatim requirements spec from {DPS workspace}/project/spec.md.

        This is the raw requirements conversation (un-summarized), preserved by
        ``core/project_submit.py`` so detail the brief omits — e.g. detailed game
        rules — still reaches the agents. Returns "" when absent (simple projects
        carry no separate spec, only the brief).
        """
        spec_file = project_path / "project" / "spec.md"
        if spec_file.exists():
            try:
                return spec_file.read_text(encoding="utf-8").strip()
            except Exception:
                return ""
        return ""

    def _load_project_brief(self, project_path: Path) -> str:
        """
        Load the project brief from {DPS workspace}/project/project_brief.md.
        Also appends any user amendments from checkpoint rejections.
        This is the brief generated by the meta-conversation, stored in the DPE workspace.
        """
        brief_file = project_path / "project" / "project_brief.md"
        content = ""
        if brief_file.exists():
            content = brief_file.read_text(encoding="utf-8")

        # Fallback: some submission paths only leave the meta-conversation
        # draft at <workspace>/draft_brief.json without promoting it to
        # project/project_brief.md. Without this, the researcher gets no brief
        # and guesses the project domain (AT-3). Read the draft as a fallback.
        if not content.strip():
            draft_file = project_path / "draft_brief.json"
            if draft_file.exists():
                try:
                    import json as _json
                    from core.meta_conversation import format_brief_as_markdown
                    draft = _json.loads(draft_file.read_text(encoding="utf-8"))
                    brief = draft.get("brief", draft) if isinstance(draft, dict) else draft
                    content = format_brief_as_markdown(brief)
                except Exception:
                    content = ""

        try:
            if not content.strip():
                return ""
            lines = content.splitlines()
            if len(lines) > 2000:
                content = "\n".join(lines[:2000]) + "\n\n... [brief truncated at 2000 lines]"

            # Append user amendments from checkpoint rejections.
            # These are scope changes explicitly requested by the user that
            # all agents (Green AND Red) must respect.
            amendments_file = project_path / "project" / "user_amendments.md"
            if amendments_file.exists():
                amendments = amendments_file.read_text(encoding="utf-8")
                if amendments.strip():
                    content += (
                        "\n\n---\n# User Amendments (from checkpoint rejections)\n"
                        "The user explicitly requested these changes when rejecting outputs. "
                        "These are NOT scope creep — they are approved additions to the brief:\n\n"
                        + amendments
                    )
            return content
        except Exception:
            return ""

    def _load_project_planning_outputs(self, project_path: Path) -> str:
        """
        Load project-level planning outputs from step directories.
        Kept for backward compat with project-level steps.
        """
        return self._load_step_relevant_context(project_path, step_id=None)

    def _load_step_relevant_context(self, project_path: Path, step_id: str | None = None) -> str:
        """
        Load project-level planning outputs filtered by step relevance.
        Each task-level step only receives the context it actually needs,
        avoiding the critical token waste of loading ALL docs into every prompt.
        """
        # Context relevance map: what each step needs from prior outputs
        # "summary" = first 100 lines, "full" = full content, "interfaces" = API/contract sections only
        CONTEXT_MAP = {
            "t_plan":  {"1": "summary", "2": "full"},
            "t_impl":  {"2": "interfaces"},
            "t_verify": {"1": "summary", "2": "interfaces"},
        }

        # For project-level steps or unmapped steps, load everything (backward compat)
        needs = CONTEXT_MAP.get(step_id, {"1": "full", "2": "full"}) if step_id else {"1": "full", "2": "full"}

        section_labels = {
            "1": "Project SOTA / Codebase Analysis (P1)",
            "2": "Project Architecture (P2)",
        }

        sections = []
        for step_key, mode in needs.items():
            step_dir = project_path / DPE_GRAPH_NAME / step_key
            if not step_dir.exists():
                continue
            for f in step_dir.glob("*"):
                if f.is_file() and f.name != "_snapshot.json" and not f.name.startswith("instruction"):
                    try:
                        content = f.read_text(encoding="utf-8")
                    except Exception:
                        continue

                    if mode == "summary":
                        content = self._summarize(content, max_lines=100)
                    elif mode == "interfaces":
                        content = self._extract_interfaces(content)
                    # "full" = no filtering

                    label = section_labels.get(step_key, f"Step {step_key}")
                    sections.append(f"### {label} — {f.name}\n{content}")

        return "\n\n".join(sections)

    @staticmethod
    def drop_preamble_steps(resolved_context: dict | None,
                            preamble_steps: list[str] | None) -> dict:
        """Drop resolved_context entries already carried by the shared preamble.

        skillflow labels a ``{step: N}`` context source ``"Step N"``. When F2
        hoists those step outputs (design docs) into the preamble, their
        resolved_context copies would duplicate the design in the prompt — so
        remove them. Driven by ``preamble_steps`` (config), no hardcoding.
        """
        if not resolved_context:
            return resolved_context or {}
        drop = {f"Step {s}" for s in (preamble_steps or [])}
        return {k: v for k, v in resolved_context.items() if k not in drop}

    @staticmethod
    def _compact_json(text: str) -> str:
        """Lossless format shrink (Phase 4): minify a pretty-printed JSON blob.

        Re-serializes the SAME data with no indentation / no inter-token spaces,
        which removes pure-whitespace tokens. If the text is not valid JSON it
        is returned unchanged, so this is safe to call on any injected blob.
        """
        import json as _json
        try:
            data = _json.loads(text)
        except (ValueError, TypeError):
            return text
        return _json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def _summarize(self, content: str, max_lines: int = 100) -> str:
        """Extract a summary by keeping first N lines of content."""
        lines = content.splitlines()
        if len(lines) <= max_lines:
            return content
        return "\n".join(lines[:max_lines]) + "\n... [summary truncated]"

    def _extract_interfaces(self, content: str) -> str:
        """
        Extract only interface/API/contract sections from architecture docs.
        Keeps sections whose headers contain: Interface, API, Contract, Function,
        Class, Module, Endpoint, or code blocks with function signatures.
        """
        import re
        lines = content.splitlines()
        result = []
        in_interface_section = False
        section_depth = 0
        interface_keywords = {"interface", "api", "contract", "endpoint", "module boundary",
                              "component", "data flow", "interaction"}

        for i, line in enumerate(lines):
            # Detect markdown headers
            header_match = re.match(r'^(#{1,4})\s+(.*)', line)
            if header_match:
                header_text = header_match.group(2).lower()
                current_depth = len(header_match.group(1))

                if any(kw in header_text for kw in interface_keywords):
                    in_interface_section = True
                    section_depth = current_depth
                    result.append(line)
                elif in_interface_section and current_depth <= section_depth:
                    # New section at same or higher level — stop including
                    in_interface_section = False
                    # Check if this new header is also interface-related
                    if any(kw in header_text for kw in interface_keywords):
                        in_interface_section = True
                        section_depth = current_depth
                        result.append(line)
                elif in_interface_section:
                    result.append(line)
            elif in_interface_section:
                result.append(line)

        if not result:
            # Fallback: keep first 150 lines if no interface sections found
            return "\n".join(lines[:150]) + "\n... [no interface sections found, showing summary]"

        extracted = "\n".join(result)
        if len(extracted.splitlines()) > 500:
            lines = extracted.splitlines()
            extracted = "\n".join(lines[:500]) + "\n... [interfaces truncated]"
        return extracted

    @staticmethod
    def _clip_context_entry(label: str, content: str, step_id: str = "") -> str:
        """Bound one [Pre-resolved Context] entry — RECOVERABLY.

        Line-based (not char-based) so the marker can name the exact line the
        agent must resume from, and say how: skillflow's `read` pages by 0-based
        start_line/end_line. A silent mid-file cut is what let an outliner miss
        the world rules entirely and invent contradicting lore.

        ONE entry is not always ONE file. `{from: repository, path: "design/"}`
        concatenates a whole directory into a single entry, each file behind its
        own "### FILE: <relpath>" header, in the SOURCE'S order — sorted by name unless the source declares
        `order:` (skillflow >=1.5.58), which puts the named files first — so which files
        survive a cut is decided by their names. Live, 2026-08-26: the game's
        design/ bundle ran 1862 lines against a 1500 budget and the tail —
        40_ux_backlog.md, 90_decisions.md, 99_changelog.md, README.md — was
        dropped whole. The architect and the PM had never once seen the
        design-decisions record, and nothing in the prompt said a file was
        missing: the marker named lines[0], i.e. the FIRST file, the one file
        guaranteed to be intact.

        So a truncated multi-file entry leads with a MANIFEST: every file, its
        length, and whether it is whole / cut / absent. An agent can fail to
        page a file it was told about; it cannot even want a file it has never
        heard of. The manifest is charged against the same budget, so the entry
        stays bounded.
        """
        # Review bundle entries are already bounded and rehashed by host
        # admission. Clipping one would invalidate its declared byte identity.
        if label.startswith("[review input "):
            from core.review_input_bundle import MAX_ITEM_BYTES
            if len(content.encode("utf-8")) <= MAX_ITEM_BYTES:
                return content
        # An entry whose producer enforces its own size contract (and fails
        # loudly past it) is passed through whole: see core/context_bounds.py.
        from core.context_bounds import is_bounded_upstream
        if is_bounded_upstream(content):
            return content
        lines = content.splitlines()
        if len(lines) <= MAX_CONTEXT_LINES:
            return content

        # `source=` is NOT optional in the hint: a clipped entry is a step-source
        # file living in that step's PROMOTED dir, which a bare read() never
        # searches (it sees only staging + repo) — it answered "File not found"
        # for exactly the case this hint exists for. skillflow labels step
        # entries "Step <id>" / "Step <id> — <file>" (context.py), so the
        # source step id is right there in the label.
        src = ""
        if label.startswith("Step "):
            src_id = label[5:].split(" — ")[0].strip()
            if src_id:
                src = f", source='step:{src_id}'"

        # Bundle headers are relative to the bundle ROOT ("### FILE: 90_decisions.md"),
        # while `read` resolves against the REPO root — measured: every read the
        # architect and PM issue is repo-relative (scripts/…, playtest/…). Emit
        # the joined path or the hint is a second dead end.
        prefix = ""
        if label.startswith("Repository — "):
            prefix = label[len("Repository — "):].strip()
            if prefix and not prefix.endswith("/"):
                prefix += "/"

        def _full(name: str) -> str:
            return f"{prefix}{name}"

        heads = [(i, m.group(1)) for i, ln in enumerate(lines)
                 if (m := _FILE_HEADER_RE.match(ln))]

        if len(heads) > 1:
            # Reserve the manifest's own lines, then re-cut so the total holds.
            budget = max(1, MAX_CONTEXT_LINES - (len(heads) + 4))
            spans = [(i, name, (heads[k + 1][0] - 1 if k + 1 < len(heads)
                                else len(lines)))
                     for k, (i, name) in enumerate(heads)]
            manifest = [f"[本条上下文共 {len(heads)} 个文件 / {len(lines)} 行，"
                        f"预算 {MAX_CONTEXT_LINES} 行。清单在前，内容在后：]"]
            target, resume_line, dropped = "", budget, []
            for i, name, stop in spans:
                n = stop - i - 1
                if stop <= budget:
                    manifest.append(f"  ✓ {_full(name)}  {n} 行  完整")
                elif i < budget:
                    shown = budget - i - 1
                    target, resume_line = name, shown
                    manifest.append(
                        f"  ✂ {_full(name)}  {n} 行  仅前 {shown} 行 —— "
                        f"续读 read(path='{_full(name)}'{src}, start_line={shown})")
                else:
                    dropped.append(name)
                    manifest.append(
                        f"  ✗ {_full(name)}  {n} 行  **未包含** —— "
                        f"read(path='{_full(name)}'{src})")
            manifest.append("")
            body = "\n".join(manifest + lines[:budget])
            resume = (f"read(path='{_full(target)}'{src}, start_line={resume_line})"
                      if target else "见上方清单")
            shown_total, total = budget, len(lines)
        else:
            # Same marker as the multi-file branch — parsed, not string-sliced.
            # A hand-rolled `head[4:]` here produced `design/FILE: one.md` the
            # moment the marker gained its token, i.e. a resume hint pointing at
            # a path that does not exist.
            m0 = _FILE_HEADER_RE.match(lines[0]) if lines else None
            target = m0.group(1) if m0 else ""
            dropped = []
            body = "\n".join(lines[:MAX_CONTEXT_LINES])
            resume = (f"read(path='{_full(target)}'{src}, start_line={MAX_CONTEXT_LINES})"
                      if target
                      else f"read(path=<上面 ### FILE: 标出的文件>{src}, start_line={MAX_CONTEXT_LINES})")
            shown_total, total = MAX_CONTEXT_LINES, len(lines)

        logger.warning(
            "prompt context %r truncated at line %d/%d (step=%s) — the agent must "
            "page the remainder via read()%s", label, shown_total, total,
            step_id or "?",
            f"; DROPPED WHOLE: {', '.join(dropped)}" if dropped else "")
        return body + (
            f"\n\n... [上下文截断：已显示前 {shown_total} 行 / 共 {total} 行。"
            f"**剩余部分依然存在，可能含关键规则/角色卡/剧情前沿**——不要臆测、不要当它不存在，"
            f"用 read 工具接着读：{resume}（start_line/end_line 为 0-based）]")

    def _load_user_rejection_history(self, project_path: Path, step_id: str) -> str:
        """
        Read user_rejection_history.json from the step's output directory.
        Returns a formatted string with all rejection entries, or empty string.
        """
        import json as _json
        history_file = project_path / DPE_GRAPH_NAME / step_id / "user_rejection_history.json"
        if not history_file.exists():
            return ""

        try:
            history = _json.loads(history_file.read_text(encoding="utf-8"))
        except (_json.JSONDecodeError, ValueError):
            return ""

        if not history:
            return ""

        parts = ["[User Rejection History — MUST ADDRESS ALL OF THE FOLLOWING]"]
        for entry in history:
            attempt = entry.get("attempt", "?")
            feedback = entry.get("user_feedback", "")
            parts.append(f"\n--- Rejection #{attempt} ---")
            parts.append(f"User feedback: {feedback}")

        # Include latest output summary if available
        latest = history[-1] if history else None
        if latest and latest.get("rejected_output_summary"):
            parts.append(f"\n[Latest Rejected Output]\n{latest['rejected_output_summary']}")

        return "\n".join(parts)
    def _detect_language_instruction(self, user_lang: str | None) -> str:
        """Build a [Language] instruction block from the user's lang preference.

        Delegates to the module-level ``build_language_instruction``.
        """
        return build_language_instruction(user_lang)
