# Run with Docker (+ Cloudflare)

The backend and web UI also ship as a container. The CLI starts it automatically if Docker is running (and reuses it if already up), or you can manage it directly:

```bash
docker compose up -d              # multi-stage build (Node.js → Svelte bundle + Python runtime); serves API + web UI on :4444
docker compose logs -f
```

API keys are **files in `~/.aitelier-secrets/`**, one per key name — the whole
dir is mounted read-only and resolved by name, so *whatever* key names your
provider tables declare just work; nothing in `docker-compose.yml` needs
editing when you add a provider. A missing file simply means "I don't use this
provider" (exception: a self-hosted endpoint with no auth still wants a
placeholder file with any content — the OpenAI client refuses to start with no
key at all).

Before the first `docker compose up -d`, create the host dirs it mounts **as your
user** — if a bind-source dir does not exist, the Docker daemon creates it as
`root:root`, and the container (which runs as your uid) crash-loops on
`sqlite3.OperationalError: unable to open database file` without ever
mentioning permissions:

```bash
mkdir -p ~/.AItelier/godot-control
mkdir -p ~/.aitelier-secrets && chmod 700 ~/.aitelier-secrets
printf '%s' "<your-key>" > ~/.aitelier-secrets/<KEY_NAME> && chmod 600 ~/.aitelier-secrets/<KEY_NAME>
# <KEY_NAME> comes from YOUR provider tables — the probe in the README's Quick Start prints the list.
# The steward's media and connection secrets, also bind-mounted:
mkdir -p -m 700 ~/.local/share/dsh-director/media ~/.local/share/aitelier/media-staging \
  ~/.local/share/aitelier/steward-mcp-secrets
# The containers run as AITELIER_UID:AITELIER_GID, default 1000:1000; the CLI
# fills them in, a bare `docker compose` does not:
[ "$(id -u):$(id -g)" = 1000:1000 ] || printf 'AITELIER_UID=%s\nAITELIER_GID=%s\n' "$(id -u)" "$(id -g)" >> .env
```

The probe that prints your key names is in the README's [Quick Start](../README.md#quick-start).
`deploy/install_dsh_host.py` ([Resident DSH drivers](dsh-driver.md#resident-dsh-drivers-install-from-a-clean-checkout-linux)) does all of this for you.

Keys in `.env` also work (`env_file:` passes them through, and the resolver
falls back to the environment) — but then they sit in the container's
environment where any subprocess that inherits it can see them. Files are the
recommended path; that is the whole reason they exist.

`docker compose up -d` also starts **aitelier-godot** — the compile/playtest
sidecar for the game pipeline. Harmless if unused; `docker compose up -d aitelier`
starts just the main service.

The sidecar's HTTP routes and their evidence rules: [The Godot builder harness](godot-builder-harness.md).

## Publish through Cloudflare

Publishing through an existing **cloudflared** connector is one line. The network
lives in `docker-compose.yml` itself and is selected BY NAME, with no
`external:` and no `-f` overlay — there used to be one, and forgetting it on a
rebuild took the public path down while every container stayed healthy.

```bash
echo 'AITELIER_EDGE_NETWORK=cloudflare_edge' >> .env   # docker network ls → your connector's
```

Confirm the name against `docker network ls` and against the network your
connector is actually on. A name that matches nothing is **created**, not
refused: the container comes up healthy, `127.0.0.1:4444` answers 200, and the
tunnel is dark with nothing logging an error. Leave the variable unset and
AItelier stays on loopback.

## Optional sidecars and external dependencies

Other than that, a clean checkout starts with no pre-existing Docker resources.
The one exception is opt-in: the **zvec-grep** semantic-search sidecar runs from
a locally built image that is not published, so it sits behind the compose
profile `zvec-grep` and a default `docker compose up -d` neither needs nor starts
it (`semantic_search` then answers "unavailable"). A host that has the image
enables it with `COMPOSE_PROFILES=zvec-grep` and `AITELIER_ZVEC_LIFECYCLE=1` in
`.env` (see `.env.example`).
Every capability that needs something outside this repo — the LLM key, web
search, media generation, the Godot gates — is optional, refuses with a message
naming the config it wants, and is listed in
**[docs/external-dependencies.md](external-dependencies.md)**. For the whole path from an empty machine to a finished pipeline — every step, what can go wrong at it, and what covers it — see **[docs/install-route.md](install-route.md)**.

## If a run looks stuck

**If a run looks stuck**, read the scheduler tick log rather than the container
log. The scheduler advances one project per tick, so a project that cannot
advance blocks the others — and the tick log is where it says why:

```bash
grep 'outcome=claim_failed' ~/.AItelier/logs/scheduler_ticks.log
# project=my-project outcome=claim_failed run=2f6c30c4
#   error=Required context source resolved to no content: finalize.
```

It rotates (5MB × 3) and lives on the mounted volume, so it survives container
recreation. One line per tick; outcomes are `idle`, `locked`, `run_start_failed`,
`active_claim`, `terminal`, `claim_failed`, `no_claim`, `executed`.

## State, port and access

State lives in host `~/.AItelier` (bind-mounted). The port is published on loopback only; expose it publicly via a **Cloudflare tunnel**. With Cloudflare Access in front, **reads are open to any logged-in user and writes are restricted to an allowlist** — set `AITELIER_CF_TEAM_DOMAIN`, `AITELIER_CF_AUD`, and `AITELIER_WRITERS` in `.env` (all listed in `.env.example`). The CLI authenticates to its own container with `AITELIER_ADMIN_TOKEN`.
