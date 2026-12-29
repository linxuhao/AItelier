# aitelier-driver

A plugin for Claude Code, Codex, Antigravity and DSH, for people who run
[AItelier](../../README.md) and want an ordinary session, led by a human, to work on its State DAG
as a *driver*: an agent with a name and a token of its own. The plugin

- binds the session to a driver, and puts the driver's state (tasks held, note index, standing
  guidance) back in front of the model after a compaction or a reopening;
- wakes the session when a letter to the driver comes, but only while the letter switch is on;
- has a check list for merges, releases and restarts, which takes its specifics from your project.

You do not need it to use AItelier, nor to call its tools: the MCP server alone does that. It is for
sessions that work with other drivers or directors over hours or days. `dsh-director` is the other
kind of driver, a resident one that runs by itself.

It works alone, and goes together with [pm-runtime](https://github.com/linxuhao/pm-runtime), which keeps
the plan of one session. State keeps the work, for everyone: which tasks there are, who does them, and when one is
done. pm-runtime keeps this session on its focus: a node of its plan names a State task by its id, and
a letter that wakes the session comes with the focus beside it (from pm-runtime 0.5.1).

## The four editions

The rules are the same in all of them. What the programs allow differs:

| | Claude Code | Codex | Antigravity CLI | DSH |
|---|---|---|---|---|
| The command | `/driver` | `$driver` | `/driver` | `/driver` |
| What a letter needs to wake the session | the session is open | the session is open | the session is open, and its model has started a background command | the session is loaded |
| After reopening a session that was receiving | goes on by itself | goes on by itself | from your next message on, once the model has started that command again | goes on by itself |
| The switch is shown | above the prompt, with a button | by the command | by the command | by the command |
| Tested on Linux with | 2.1.354 | 0.177.4 | 1.6.2 | 0.4.0-rc.1 |

- **Codex** runs a plugin's hooks only once you have trusted them: open `/hooks` after installing,
  and again after each update of the plugin. The command must be the whole message.
- **Antigravity** tells only the session's own commands how to send it a message. So the plugin asks
  the model to start one, `node …/dist/listen.mjs <session>`; unless you allow commands in general,
  Antigravity asks you for permission. It ends with Antigravity. Answers to `/driver` appear with a
  warning sign, because that is the only way for a plugin to answer without calling a model.
  The Antigravity app is untested.
- Codex and Antigravity need `node` (built for version 22 or later, tested with 25).
- DSH 0.4.0-rc.1 requires Node.js `^24.22.3 || >=26.13.1`. We tested with 24.24.0 on Linux.
  Windows and macOS are untested.

On one machine all editions share their state: `pause all` closes the sessions of all four, and only
one session at a time receives the letters of a driver.

## What you need

- A running AItelier backend with the State DAG and driver identity. The plugin says so if the
  backend may be too old.
- One of the four programs; Claude Code with the function-hooks runtime.
- Shell access to the machine AItelier runs on, once, to register the driver.

## Set up

Type `/driver` (in Codex `$driver`) in a session at any point: it names the first thing that is missing and how to put
it right.

**1. Install**, in a terminal:

```
# Claude Code
claude plugin install aitelier-driver --marketplace linxuhao/AItelier

# Codex; then trust the hooks in /hooks
codex plugin marketplace add linxuhao/AItelier
codex plugin add aitelier-driver@aitelier

# Antigravity
agy plugin install https://github.com/linxuhao/AItelier/tree/main/integrations/aitelier-driver/antigravity

# DSH; then restart the profile
dsh plugin --profile <profile> add "github:linxuhao/AItelier#path:integrations/aitelier-driver/dsh"
```

The backend is taken to be at `http://127.0.0.1:4444`. For another address, now or later:

```
# Claude Code
echo '{"backend_url":"<address>"}' | claude plugin configure aitelier-driver@aitelier --values-stdin

# the others
mkdir -p ~/.config/aitelier-driver && echo '<address>' > ~/.config/aitelier-driver/backend_url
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

**4. If your session runs on another machine**, copy the token file there and keep a tunnel open:

```
mkdir -p -m 700 ~/.aitelier-drivers
scp -p <user>@<server>:.aitelier-drivers/<driver>.token ~/.aitelier-drivers/
chmod 600 ~/.aitelier-drivers/<driver>.token
ssh -N -L 4444:127.0.0.1:4444 <user>@<server>
```

With the tunnel the address stays `http://127.0.0.1:4444`. An AItelier published through Cloudflare
does not accept driver tokens on that route: use the tunnel.

**5. Connect the MCP server** as the same driver, so that the model can acknowledge letters and work
on the State DAG. For Codex, Antigravity and DSH, `/driver` prints what to write and where. For Claude
Code, the token stays out of your shell history and of its configuration: the helper reads its file
whenever a session connects.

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

`/aitelier-driver:release-check merge <commit>` (in Codex `$release-check`), or `... restart <service>`, or your own words: the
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
- Letters wait for the end of the turn that runs, not for background agents or workflows that go on
  after it. Those the session has acknowledged by itself meanwhile do not wake it.
- A wake is a turn: the model reads the whole conversation again, and after a long idle time the
  prompt cache has expired, so a long session pays for its full context. Letters that come
  less than ten seconds apart are one wake, for at most a minute. There is no automatic limit: pause when you do not need letters. Each wake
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
  letters are kept there. Codex and Antigravity keep a few flags per session there too, and
  `errors.log`, where a failed hook is written down.

## Uninstall

```
# Claude Code
claude plugin uninstall aitelier-driver@aitelier
claude plugin marketplace remove aitelier
claude mcp remove aitelier -s user

# Codex
codex plugin remove aitelier-driver@aitelier
codex plugin marketplace remove aitelier

# Antigravity
agy plugin uninstall aitelier-driver

# DSH
dsh plugin --profile <profile> remove aitelier-driver-dsh

# once no edition is left
rm -rf ~/.local/state/aitelier-driver ~/.config/aitelier-driver
```

In Codex, Antigravity and DSH also take the MCP server out of the file you wrote it to.

The token file in `~/.aitelier-drivers/` stays until you delete it. The driver stays registered on
the backend; `docs/driver-identity.md` says how to suspend it.

## Development

`core/` holds the rules and reaches the outside only through the interfaces in `core/host.ts`.
`claude/` is the Claude Code plugin; its `src/` is a generated copy of `core/`, because an installed
plugin has only its own folder. `codex/`, `antigravity/` and `dsh/` hold an `adapter/` each and the
bundle built from it in `dist/`, which is committed because it is what gets installed; `node/` is
what they share. After a change in `core/`, `node/` or an adapter: `npm run sync && npm run build`.

```
npm ci
npm test                       # the copies, the bundles, the core, and the Claude Code plugin on the real engine
npm run test:codex             # the real program, with a stand-in backend and a scripted model
npm run test:dsh               # the same for DSH
npm run test:antigravity       # the real program and its real model: uses your sign-in, about ten short calls
claude plugin validate claude
agy plugin validate --strict antigravity
```

The DSH test loads the plugin through its profile bundle and prints the DSH version and path.
To reproduce the tested setup with a supported Node.js version, run from this directory after `npm ci`.

```sh
npm install --prefix "$HOME/.local/share/aitelier-driver-dsh" --save-exact @deepseek-ai/dsh@0.4.0-rc.1
npm run test:dsh
```

Set `DSH_ENTRY` to a different DSH installation’s absolute `lib/bin.js` path to test it.
Without an override the test prefers the installation above and falls back to
`~/.local/share/aitelier-dsh`.
