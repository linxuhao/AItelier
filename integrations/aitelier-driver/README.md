# aitelier-driver

A Claude Code plugin for people who run [AItelier](../../README.md) and want an ordinary Claude
Code session, led by a human, to work on its State DAG as a *driver*: an agent with a name and a
token of its own. The plugin

- binds the session to a driver, and puts the driver's state (tasks held, note index, standing
  guidance) back in front of the model after a compaction or a reopening;
- wakes the session when a letter to the driver comes, but only while the letter switch is on;
- has a check list for merges, releases and restarts, which takes its specifics from your project.

You do not need it to use AItelier, nor to call its tools from Claude Code: the MCP server alone
does that. It is for sessions that work with other drivers or directors over hours or days.
`dsh-director` is the other kind of driver, a resident one that runs by itself. Codex support is
planned; only `claude/` exists so far.

## What you need

- A running AItelier backend with the State DAG and driver identity. The plugin says so if the
  backend may be too old.
- Claude Code with the function-hooks runtime. Tested on 2.1.354, on Linux. Windows is untested.
- Shell access to the machine AItelier runs on, once, to register the driver.

## Set up

Type `/driver` in a session at any point: it names the first thing that is missing and how to put
it right.

**1. Install**, in a terminal:

```
claude plugin install aitelier-driver --marketplace linxuhao/AItelier
```

The backend is taken to be at `http://127.0.0.1:4444`. For another address, now or later:

```
echo '{"backend_url":"<address>"}' | claude plugin configure aitelier-driver@aitelier --values-stdin
```

Plain `http` is accepted for this machine only, because your driver token goes with every request;
any `https` address is accepted. A session that is already bound must be bound again after a change
of address.

**2. Turn driver identity on.** It is off by default. On the server, in the AItelier checkout:

```
mkdir -p -m 700 ~/.aitelier-secrets
python3 -c "import secrets; print(secrets.token_urlsafe(48))" > ~/.aitelier-secrets/AITELIER_DRIVER_TOKEN_PEPPER
chmod 600 ~/.aitelier-secrets/AITELIER_DRIVER_TOKEN_PEPPER
```

If the checkout has no `.env` yet, make it with `cp .env.example .env`. Put
`AITELIER_DRIVER_IDENTITY=on` in it, and `AITELIER_ADMIN_TOKEN=<a long random text>` if it
has none, because registering needs it. Then `docker compose up -d`. Do the first command once only:
a new secret ends every driver token.

**3. Register a driver**, in the same checkout. The id has lower-case letters, digits, dots,
hyphens and underscores; `me` does not work as an id.

```
python3 scripts/driver_token.py self-register <driver> --display-name "<name>" --host-label "<machine>"
```

This writes `~/.aitelier-drivers/<driver>.token`, readable by you alone, and does not print it. More
in [docs/driver-identity.md](../../docs/driver-identity.md).

**4. If Claude Code runs on another machine**, copy the token file there and keep a tunnel open:

```
mkdir -p -m 700 ~/.aitelier-drivers
scp -p <user>@<server>:.aitelier-drivers/<driver>.token ~/.aitelier-drivers/
chmod 600 ~/.aitelier-drivers/<driver>.token
ssh -N -L 4444:127.0.0.1:4444 <user>@<server>
```

With the tunnel the address stays `http://127.0.0.1:4444`. An AItelier published through Cloudflare
does not accept driver tokens on that route: use the tunnel.

**5. Connect the MCP server** as the same driver, so that the model can acknowledge letters and work
on the State DAG. The token stays out of your shell history and of Claude Code's configuration: the
helper reads its file whenever a session connects.

```
claude mcp add-json --scope user aitelier - <<'EOF'
{"type":"http","url":"http://127.0.0.1:4444/mcp","headersHelper":"printf '{\"X-AItelier-Driver-Token\":\"%s\"}' \"$(cat ~/.aitelier-drivers/<driver>.token)\""}
EOF
```

**6. Bind**, in a new session: `/driver bind <driver> <project>`, with the id of a State DAG project.

## The switch

| State | How it gets there | Who may open it |
|---|---|---|
| off (the default) | a new binding; the model pauses; another session takes over; the address changes | the human or the model |
| receiving | `/driver listen`, the button, or the model's `driver_listen` | |
| closed by hand | `/driver pause`, `/driver pause all`, `/driver stop`, or the button | the human only |

A manual close survives compaction, reopening, unbinding, a new binding and a new address. While the
switch is off no new wait starts, and one under way ends within about 50 seconds. Letters stay unread
in AItelier, and your next words carry their number.

## Commands

```
/driver                                                status, or what is still missing
/driver bind <driver> <project> [--letters <project>]  bind; --letters also reads that project's mailbox
/driver listen [--take]                                receive letters; --take takes over from another session
/driver pause [session|all]                            close by hand: this session, another, or all
/driver stop                                           close by hand and unbind
/driver list                                           every bound session on this machine
```

## The release check

`/aitelier-driver:release-check merge <commit>`, or `... restart <service>`, or your own words: the
model checks whether that merge, push, release or restart is ready, reports each point as met, not
met or unknown with its evidence, and looks again afterwards. It also starts this by itself before
such an action. It approves nothing and needs no binding.

The skill holds general questions only. What your project requires comes from the project: put it
under a "Release checks" heading in its `AGENTS.md` or `CLAUDE.md`, or in a file one of them names.
For example:

```
## Release checks
- `make test` passes on the merged result.
- A user-visible change has a line in CHANGELOG.md.
- Restarting the worker cuts running jobs off: `bin/jobs --running` must be empty.
```

## What it costs

- Waiting is an HTTP request to your backend and uses no model tokens.
- A wake is a turn: the model reads the whole conversation again, and after a long idle time the
  prompt cache has expired, so a long session pays for its full context. News is gathered for a
  minute into one wake. There is no automatic limit: pause when you do not need letters. Each wake
  reminds the model of that.
- The brief, once per start, reopening and compaction, holds the project's whole note index.

## What is sent where

- The plugin talks to `backend_url` and nothing else, and follows no redirect. It sends the driver
  token in a header, and the ids of the driver, project, attempts and mailbox it asks about. It only
  reads; waiting shows the driver as online.
- Letters, tasks and notes become part of the conversation, and go to the model provider with it.
- The token is read from its file for each request, and is written, logged and shown nowhere.
- On this machine it keeps `~/.local/state/aitelier-driver/`: per session its folder, driver,
  project, address, switch and counts, and `control.json`, by which sessions pause each other. No
  letters are kept there.

## Uninstall

```
claude plugin uninstall aitelier-driver@aitelier
claude plugin marketplace remove aitelier
claude mcp remove aitelier -s user
rm -r ~/.local/state/aitelier-driver
```

The token file in `~/.aitelier-drivers/` stays until you delete it. The driver stays registered on
the backend; `docs/driver-identity.md` says how to suspend it.

## Development

`core/` holds the rules and does no I/O. `claude/` is the plugin; its `src/` is a generated copy of
`core/`, because an installed plugin has only its own folder. After changing `core/`, run
`npm run sync`.

```
npm test                       # the copy, the core, and the plugin on the real engine with a fake backend
claude plugin validate claude
```
