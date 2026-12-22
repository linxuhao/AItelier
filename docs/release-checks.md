# Release checks

What to check before AItelier itself is merged, pushed or restarted, on top of the usual review and
approval. For a project that AItelier works on, use that project's own rules instead.

## Merge and push

- Tests run in a throwaway container on the merged result, never in the production container. The
  limits are in `AGENTS.md`, the job plans in `tests/README.md` ("Gate modes"): `merge` for a change
  to code the backend runs, `targeted` for one that touches docs only.
- A change to `integrations/aitelier-driver` needs `npm test` there. It runs on the host.
- Take top-level `final/`, `logs/` and review reports out of a candidate branch before it is merged.
- The repository is public: no names or facts of other State projects, no State dumps, no host names.
- The backend container mounts the checkout at `/app`. A merge there changes files under a running
  backend. Python already loaded stays as it was; files the backend reads during use change at
  once. If the two do not fit together, merge and restart in one window.

## What a change needs

| Changed | Needs | Interrupts |
|---|---|---|
| docs, tests, `integrations/aitelier-driver` | nothing | nothing |
| Python the backend loads | `docker compose up -d --no-deps --force-recreate aitelier`; plain `up -d` leaves the container alone if only mounted files changed | State, pipelines and model calls, for some seconds |
| `web/src`, `Dockerfile`, `pyproject.toml` | `docker compose build aitelier` first, then the same | the same |
| `docker/godot` | `docker compose up -d --no-deps --force-recreate godot-builder` | play tests |
| `integrations/dsh-driver`, `integrations/dsh-director` | `systemctl --user restart aitelier-dsh-host.service` | every resident director and the steward, with all their child processes |

## Before a restart

- `observe_deployment_quiescence` names the work in progress on the backend.
- Directors with running child sessions or watched jobs agree to the time.

## After a restart

- Backend: `GET /health` gives `status` and `state_door.verdict` as `ok`, `process.started_at` after
  the restart, and `source_identity.vcs.commit` equal to the merged commit.
- DSH host: each director's session log grows again. A live process is not enough.
