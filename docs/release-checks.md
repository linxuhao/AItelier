# Release checks

What to check before AItelier itself is merged, pushed or restarted, on top of the usual review and
approval. For a project that AItelier works on, use that project's own rules instead.

## Merge and push

- `python3 scripts/gate_modes.py --mode targeted --changed <paths>` names the tests a change needs,
  or refuses and prescribes `merge`, the whole suite (`tests/README.md`, "Gate modes"). They run on
  the merged result in a throwaway container, never in the production one; `AGENTS.md` has the limits.
- A change to `integrations/aitelier-driver` needs `npm test` in that folder as well, on a machine
  with Claude Code: the image has no `claude`.
- Take top-level `final/`, `logs/` and `reports/` out of a candidate branch before it is merged.
- The repository is public: no names or facts of other State projects, no State dumps, no host names.
- The backend container mounts the checkout at `/app`. A merge there changes files under a running
  backend. Python and configuration already loaded stay as they were; files read during use, such as
  `templates/`, change at once. If the two do not fit together, merge and restart in one window.

## What a change needs

| Changed | Needs |
|---|---|
| docs and tests, also those under `integrations/`, except what `integrations/aitelier-driver` ships | nothing |
| Python the backend loads, `agent_configs/`, `model_routes.json` | recreate the backend |
| anything under `web/` that is built, `Dockerfile`, `pyproject.toml` | build the backend image, then recreate |
| `docker/godot` | recreate the Godot sidecar; after a change to `Dockerfile.godot`, build it first |
| code, prompts or roles in `integrations/dsh-driver` or `integrations/dsh-director` | restart the drivers that use it, or the DSH host |
| `core/dsh_host.py` | restart the DSH host |
| `core/dsh_driver.py` and what it imports | both: the DSH host and the backend load it |
| the DSH version or its lock file, `deploy/install_dsh_host.py` | run the installer again (`docs/dsh-driver.md`), and build the backend image |
| `integrations/aitelier-driver`, its skills included | no service; each user runs `claude plugin update aitelier-driver@aitelier` and restarts Claude Code. Without a new `version` in `plugin.json` they get nothing |

| Action | Command | Interrupts |
|---|---|---|
| recreate the backend | `docker compose up -d --no-deps --force-recreate aitelier`; without `--force-recreate` a change to mounted files alone does nothing | State, pipelines and model calls, for some seconds |
| recreate the Godot sidecar | the same with `godot-builder` | every compile, script check and play test in progress |
| restart one driver | `SIGTERM` to its process; the host starts it again in the same session | that driver and its child processes |
| restart the DSH host | `systemctl --user restart aitelier-dsh-host.service` | every resident director and the steward, with all their child processes |

## Risk-tiered gate

Development uses targeted fast checks and an independent workspace/visual preview; review follows
completion, and the full suite is not paid at every step. The light path is narrow, opt-in and
conservative — ordinary/unknown code is never automatically low-risk, and arbitrary code or
function-body changes always take the full gate.

A change may use `--mode light` only with verified Git object proofs: two resolved, distinct base
and tip commit shas, the complete unfiltered NUL-exact base..tip name-status scope (final NUL
required; ambiguous/non-canonical/duplicate paths refused), the full diff digest (SHA-256 of the
complete diff text), pre/post blobs read from commits with `git show` (caller source overrides
ignored), and exact agreement with declared changed paths (omitted/extra paths, added/deleted/
renamed files including new tests, and affected-test bypasses refuse; fabricated revisions or
mismatched scope/digest refuse). It must stay a bounded modification (`M`) of existing files inside
one explicit low-risk class: `provider-error-classification` allows ONLY named module-level
declarative constant/regex assignments in `core/llm_quota.py` (`_QUOTA_RESET_RE`,
`_SPENT_WINDOW_RE`, `_QUOTA_RESET_IN_RE`, `_SPEND_LIMIT_RE`, `_REGAIN_ACCESS_RE`) whose RHS is pure
literal data or `re.compile(literal string[, flags])`, with every import, function, class and other
statement AST-identical and symbol kinds preserved (function/PR logic changes, including
`core/ai_router.py`, always take the full gate); `presentational-ui-text` allows only static
stylesheets `web/src/app.css` and `cli/tui/styles.tcss` with token bans;
`local-non-shared-state-edit` allows only the static non-executable local TUI stylesheet text
`cli/tui/styles.tcss` (no Python/local-state function bodies). Auxiliary paths are existing
modified pytest files and non-executable documentation (`docs/*.md`, `design/*.md`,
`tests/README.md`, `README.md`); prompt templates and `AGENTS.md` are excluded. Globs are
path-component-safe.

Evidence must be distinct retained structured JSON records bound to the reviewed
`diff_id`/`traceability.diff_identity` and `tip` commit, each carrying `role`, `diff_id`, `tip`,
`outcome` and `reference`: `failure_reproduction` outcome `reproduced_before_fix`,
`smoke_verification` outcome `passed`, `review` outcome `approved` with meaningful distinct
`author`/`reviewer`, `reviewed_diff_id` and `reviewed_commit`, `rollback_plan` outcome `available`,
and `full_regression_record` outcome `recorded` or `deferred` with `binding` equal to the reviewed
diff_id in BOTH outcomes. Each record's `reference` must name a distinct existing non-empty
retained JSON or Markdown supporting artifact (not another evidence record) that is itself bound to
the reviewed diff_id and tip commit and demonstrates the same role/outcome (JSON artifacts carry
role/diff_id/tip/outcome plus review identity/verdict and full-regression binding; Markdown reports
must contain diff_id, tip, role/outcome markers and review identities). Reusing one file for two
roles, non-JSON/README files, negative/nonexistent references and inconsistent bindings refuse.
`affected_tests` lists existing modified pytest files from the complete diff. Merge keeps short
smoke/health verification and is rollback-ready; the full regression is concentrated later by time
or accumulated change. Trust boundary: the planner verifies existence, parsing, bindings and
identity consistency, not cryptographic unforgeability of events or reviewer identity; forgery
resistance needs a trusted evidence/review source outside the planner.

High-risk changes always keep the full strict gate: State data writes, auth/security/permission,
persistence migrations, cross-project concurrency/scheduling, deployment mechanisms, and any scope
that is unknown, unbounded or expanding. The existing real quiescence, owner, identity and resource
protections are unchanged.

Emergency service recovery may use the same short gate with the same evidence bar; it must record
the full regression afterward, and if that regression is red, diagnose the failure or roll back.

## Before a restart

- The MCP tool `observe_deployment_quiescence` names the work in progress: on the backend, on the
  sidecars, and external attempts and leases in State. It is a write tool, needs a backend that has
  finished starting, and leaves out commands and error texts. A quiet answer is not permission.
- Directors with running child sessions or watched jobs agree to the time.

## After a restart

- Backend: `GET /health` gives `status` and `state_door.verdict` as `ok`, `process.started_at` after
  the restart, and in `source_identity.vcs` the merged `commit` with `dirty` false.
- DSH host or driver: each director's session log grows again. A live process is not enough.
