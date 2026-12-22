# aitelier-driver

A plugin that lets an ordinary Claude Code session, led by a human, work as an AItelier driver.
It binds the session to a driver identity, puts the driver's state back in front of the model
after a compaction or a reopening, and wakes the session when a letter comes, but only while the
letter switch is on. Codex is planned; only `claude/` exists so far.

`dsh-director` is the other kind of driver: a resident director that runs by itself.

## The switch

| State | How it gets there | Who may open it |
|---|---|---|
| automatic off (the default) | a new binding; the model pauses; another session takes over | the human or the model |
| receiving | `/driver listen`, the button, or the model's `driver_listen` | |
| manual off | `/driver pause`, `/driver pause all`, `/driver stop`, or the button | the human only |

A manual close survives compaction, reopening, unbinding and a new binding. While the switch is
off nothing is polled; letters stay unread in State, and the human's next words carry their number.

Waiting is a local HTTP request and costs no model tokens. A wake does: it carries the letters to
this driver, attempts of its own that others ended, and its expired leases, gathered for a minute.

## Commands

```
/driver                                                status
/driver bind <driver> <project> [--letters <project>]  bind; --letters also reads that project's mailbox
/driver listen [--take]                                open; --take takes over from another session
/driver pause [session|all]                            close by hand: this session, another, or all
/driver stop                                           close by hand and unbind
/driver list                                           every bound session on this machine
```

A driver needs its own token in `~/.aitelier-drivers/<driver>.token`
(`python3 scripts/driver_token.py self-register`). The plugin sends it in the request header and
puts it nowhere else.

## Files

`core/` holds the rules and does no I/O. `claude/` is the plugin; its `src/` is a generated copy of
`core/`, because an installed plugin has only its own folder. After changing `core/`, run
`npm run sync`.

On the machine: `~/.local/state/aitelier-driver/sessions/<session>.json`, written by that session
alone, and `control.json` beside `sessions/`, which carries pauses between sessions and says which
session receives for a driver.

## Tests

```
npm test                       # the copy, the core, and the plugin on the real engine with a fake backend
claude plugin validate claude
```
