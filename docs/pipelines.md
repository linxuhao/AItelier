# Deterministic pipelines (SkillFlow)

When a task fits an existing pipeline, a director (or any MCP agent) can hand it to a
**deterministic, fully audited SkillFlow pipeline** instead of a native worker. Pipelines run on
[SkillFlow](https://github.com/linxuhao/SkillFlow) (MIT, on PyPI as `skillflow-py`, embeddable in
any agent system); a pipeline
run attached to a State node is just another attempt, so its result is a candidate like any
other.

- **Engine-traversed graphs** — during a run the graph is fixed and traversed by the engine, not
  improvised by an LLM. Conditional outcomes may differ and retry paths may contain cycles; loops,
  gates, retries and recovery are the engine's job.
- **Least privilege** — each agent sees only the context it declares, and SkillFlow generates a
  constrained **write tool per declared output** (and gates reads to declared context), so an agent
  cannot read or write a file outside its contract.
- **Fully traceable** — every run keeps an append-only audit trace that is never deleted: each
  step, prompt, model response and tool call.
- **Checkpoints and adversarial review** — approve/reject-with-feedback checkpoints between stages;
  in the DPE pipeline every step is produced by a Green (Maker) agent and reviewed by a Red
  (Checker) agent before it advances.
- **Config-agnostic** — a pipeline can be anything; nothing in the engine is hardcoded to one
  workflow.
- **Structured but dynamic** — *between* runs an agent can generate a new pipeline from a
  description, drive it, read the trace of what broke and edit it, all over MCP.

The bundled **DPE** pipeline delivers software (research → architect → plan → implement →
verify); [Generate a workflow from a description](#generate-a-workflow-from-a-description) builds
new ones.

## See it in action

**Browse a live deployment right now: [aitelier.linxuhao.app](https://aitelier.linxuhao.app)** (public read access). Open any run and watch the pipeline graph with the **current step highlighted and its trace streaming live beside it** — for example, [a real game-feature run](https://aitelier.linxuhao.app/#/projects/jinyong-hud). Reads are open to anyone; writes require the Cloudflare Access allowlist ([how that split works](deploy-docker-cloudflare.md)).

A typical run with the DPE software-delivery pipeline:

1. **Describe what you want.** Start a run with your goal: from the CLI (`aitelier --oneshot "build me a todo app"`), or with `run_pipeline` over MCP from your own agent or a director.
2. **Watch it work, with checkpoints.** Research → Architect → PM → per-task Plan/Implement/Review → Final Verification. It **pauses at review checkpoints** so you can **approve** or **reject with feedback** (e.g. *"the design is missing input validation"*) and watch the agent revise.
3. **Inspect the trace.** Every prompt, response, and tool call is in an append-only audit log — answer "why did it do that?" for any step, after the fact.
4. **Run the result.** The generated project (code + tests + README) lands in your workspace, ready to run.

### Recorded demo: the e-commerce run

The DPE pipeline planning, building, and reviewing a real e-commerce app — a customer storefront **and** an admin panel — end to end: **66 pipeline steps, 0 failures, entirely on cheap non-frontier models** (DeepSeek — no GPT/Claude/Gemini in the loop). *Separately*, when a bug report was later fed back in, AItelier diagnosed and fixed its own code (see below).

**The generated app — customer storefront & admin panel** (from a single goal, pure Python standard library)

**📂 Browse the full generated source: [linxuhao/aitelier-e-commerce-store-demo](https://github.com/linxuhao/aitelier-e-commerce-store-demo)** — every file was produced by the pipeline (the commit history *is* the build log); only its README is hand-written.

| Customer storefront | Admin panel |
| --- | --- |
| ![Client](demo/aitelier_client_demo.gif) | ![Admin](demo/aitelier_admin_demo.gif) |

> Browse → cart → checkout → order confirmed, and admin login → dashboard → add / edit / delete.

**Every decision is auditable — the trace API**

![Trace API](demo/aitelier_trace_api_demo.gif)

> 1000+ durable records per run — every prompt, model response, tool call, and Green/Red review verdict — queryable by step or category.

**What this run demonstrates**
- The **goal-loop fired autonomously** (final verifier → back to planning → converged on the next pass) — not scripted.
- Re-pointed at the existing codebase with a bug report, AItelier **diagnosed the root cause and authored the fix itself**.
- The intelligence is in the **orchestration**, not the model bill — the whole pipeline runs on DeepSeek `v4-flash` / `v4-pro`.

> Honest caveat: the bug in that later report (in the cart) slipped past the pipeline's verifier because it reviews code *statically* and doesn't yet run the app — see [Project status](../README.md#project-status) and [Roadmap](../README.md#roadmap). Finding it required running the app by hand; AItelier then fixed it.

## Generate a workflow from a description

**Don't want to hand-write a pipeline? Describe it.** ✅ *Works today.* From any external agent [over MCP](../README.md#use-aitelier-from-another-agent-mcp), the `generate_pipeline` tool turns a plain-language workflow into a real, runnable [SkillFlow](https://github.com/linxuhao/SkillFlow) pipeline — grounded in the live tool registry, self-provisioning any tools it needs, and gated before it ships. No YAML by hand, no server restart.

1. **Describe it.** *"Make a pipeline that researches a topic, drafts a summary, then fact-checks it."* The grounded `pipeline_forge` generator surveys the real tool registry → designs the graph → **builds and registers any missing tools** → emits the config → passes a 3-part gate (lint + registry check + dry-run smoke) → pauses at a review checkpoint.
2. **It's registered automatically.** On approval the graph lands under a namespaced name like `gen_research_draft_factcheck` (the `gen_` prefix can never clash with a built-in config).
3. **Run it by name.** *"Run it on 'CRISPR gene editing'."* → `run_pipeline` launches it, and it shows up in the dashboards — and the trace — like any other run.
4. **Iterate in place.** *"Add a citation step and run it again."* → re-describe it under the **same name** and it's **updated in place**; the next run uses the new version.

Every generated run gets the same deterministic execution, human checkpoints, and append-only trace as the DPE pipeline. Generated pipelines are stored as gitignored user data under `~/.AItelier/configs/`, so they survive a restart but never land in the repo. This is the working core of the [no-code workflow platform](../README.md#roadmap) — the visual builder on top of it is still to come.

## The pipeline tools over MCP

The [MCP endpoint](../README.md#use-aitelier-from-another-agent-mcp) carries, besides list / get / edit on the four artefact kinds:

- **`run_pipeline` + `wait_for_run` + `answer_checkpoint`** — start a run (returns immediately; runs are long and may pause for approval) and block until it settles at a checkpoint, completion, *or failure* — push-based, no polling. Checkpoints stay first-class in this frame: the **calling agent** can approve or reject-with-feedback itself, or escalate the decision to its human.
- **the full generate → drive → observe → fix loop** — `generate_pipeline` writes a new pipeline ([how generation works](#generate-a-workflow-from-a-description)), `run_pipeline` + `wait_for_run` + `answer_checkpoint` drive it, `get_run_summary` and the `trace_*` tools say what broke, and the `edit_*` tools fix it. AItelier's scheduler runs the pipeline; the external agent only decides at checkpoints and between runs.
- **the model routing tables** — `get_available_models` says which models this deployment serves and whether each endpoint behind them can actually answer; `add_provider` / `map_model` / `unmap_model` / `delete_*` edit them. Which vendors you use is deployment config, so this is how an agent configures a machine it did not set up.
- **`export_pipeline` / `import_pipeline`** — carry a generated pipeline between machines as **one self-contained JSON bundle**: its graph, its roles *with* their prompts, and any custom tool it needs. Import validates everything before writing, renames safely, and refuses to silently overwrite a same-named tool that differs.

## Pipeline configuration

To change which models or agents the pipeline uses, edit the config files directly:

- **`llm_providers.json` + `model_routes.json`** — providers, endpoints, and which endpoints serve each model name; the full story is [docs/models-and-providers.md](models-and-providers.md).
- **`agent_configs/`** — per-role model, template, tools, and thinking settings. Every agent's model is just a YAML field here: the DPE pipeline roles live in `dpe_default.yaml`, and the requirements-conversation graph (`configs/meta_conversation.yaml`) takes its models from the `intent_detector` and `meta_conversation_agent` roles in `meta_conversation.yaml` — configurable exactly like the pipeline roles. (Its `meta_agent` and `compacter` sections configured the retired chat butler and are read by nothing now. The `/api/meta` Q&A routes' `MetaConversationAgent` does not read this file: it takes the `meta_conversation:` section of an optional `dpe_roles_config.yaml`, else built-in defaults.)
- **`templates/`** — the LLM prompt templates each step uses
- **`AITELIER_HOST_AGENT_MODEL`** (env, default `ark/deepseek-v4-flash`) — the model for skillflow *host-delegated* agents. A **generated** pipeline ships its agents as `model:"host"` with the prompt embedded; AItelier maps that single token to this one model, so you don't declare a per-role config for them (see [Generate a workflow from a description](#generate-a-workflow-from-a-description)).

## How a pipeline runs

Deterministic pipelines are **SkillFlow graphs** of stateless agent steps. The SkillFlow engine owns traversal, tool execution, checkpoints, and the durable trace; AItelier supplies the agents, templates, tools, and UI.

Agents never hold state in memory. Each step receives its context from the outputs of prior steps, writes its results into a per-step staging directory that the engine validates and then promotes, and every promoted change is committed to **Git (event sourcing)** — so any run can be replayed or inspected after the fact. A scheduler drives the loop one step at a time: `advance → claim → execute → confirm`. The default DPE pipeline applies this to software delivery, but because a pipeline is just config, the same engine runs any auditable multi-agent workflow.

The DPE pipeline's test step gates node projects automatically: it finds `package.json` (root or one level deep, e.g. `web/`) and runs `npm ci` + `npm run build` + `npm test`, folding failures into the goal-loop.
