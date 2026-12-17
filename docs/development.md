# Developing AItelier: layout, tests, web frontend

## Codebase layout

As a codebase, AItelier is a **host application** on top of the SkillFlow framework:

- **Configs** (`configs/`, `agent_configs/`) — pipeline graph and LLM agent definitions
- **Templates** (`templates/`) — per-step LLM system prompts
- **Tools** (`aitelier/tools/`) — AItelier custom tools + SkillFlow native tools
- **Core** (`core/`) — agents, scheduler, AI router, DB, workspace
- **API** (`api/`, `web_api/`) — the CLI backend, plus an early multi-tenant Web backend. Includes admin endpoints (`/api/admin/`) for user tracking with per-user delete, writer-only access via Cloudflare Access, and the MCP endpoint (`api/mcp_router.py`, served at `/mcp`) that exposes the pipeline surface to external agents.
- **Web** (`web/`) — Svelte 5 + Vite SPA, compiled to `web/dist/` and served by FastAPI
- **CLI** (`cli/`) — Rich TUI dashboard

## Tests

```bash
pytest tests/unit/ -v          # 10,051 tests (default addopts selection)
pytest tests/integration/ -v   # 1,031 tests (default addopts selection)
pytest tests/ -v               # full suite: 11,529 tests (default addopts selection)
```

Counts are what `pytest --collect-only -q <path>` reports on this tree, measured 2026-11-09 at `f52d8747`; each number belongs to the path named on its own line, and they drift as tests are added. Run them only in a throwaway container (see `AGENTS.md`), never inside the production container.

Plain `pytest` selects every tier (it is the repository gate); for a fast local run add `-m "not network and not docker and not baked_toolchain and not slow"`. Tiers, parallel runs and duration-based sharding: [tests/README.md](../tests/README.md).

## Web Frontend

A **Svelte 5 + Vite** SPA (`web/src/`); the compiled bundle (`web/dist/`) is served directly by the FastAPI backend. It ships in **8 languages** (en, zh-CN, zh-TW, ja, ko, fr, de, es) with live language switching.

```bash
cd web
npm install && npm run build    # compile to web/dist/
npm test                        # vitest (stores, lib, views)
npm run lint                    # ESLint + eslint-plugin-svelte
node audit-i18n.mjs             # verify every t() key exists in all 8 languages
```

## Output destinations and this engine build

Code agents use `output.target: code` to write directly to their run worktree;
plans and reports retain `output.target: artifact` and artifact publication.
See [migration and restart guide](output-target-migration.md). This checkout exact-pins the reviewed public engine release; install with
`pip install -e .`, or rebuild the Docker image.
