# Run a director or steward in DSH (no backend)

The director that drives AItelier's projects also runs on its own, as a plugin for
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness): one DSH process, a directory
of plain files, no server or database. Drop a task into its `inbox/`; it records a work item,
freezes a plan from a reviewed template, hands it to a native DSH worker, checks what the worker
delivered (the plan's own commands, not the worker's word), and sleeps when nothing is left. Set
`rootRole: steward` and the same plugin is a long-running assistant you talk to, with a git-backed
memory of what you told it.

It runs the three levels described in
[Three levels: steward, director, worker](../README.md#three-levels-steward-director-worker), each a DSH
session with one job and only the tools that job needs.

The steward has **chat channels** on either host. Standalone, `rootRole: steward` with
`channels: true` lets it talk with you on Slack and WeChat as well as in its DSH
([Chat channels](../integrations/dsh-director/README.md#chat-channels)). In AItelier itself the backend
is the host and adds more: once your Slack and/or WeChat account is bound on the dashboard (Steward card → **Channels**: Slack is a bot
you DM, WeChat logs in by a QR code shown only there; either binds by sending the bot a six-digit
code), you run most things from your phone:

- talk to the steward, which remembers across channels and the dashboard, and hands your words to
  the right project's director (one per State DAG), relaying what the directors report back;
- answer a director's question by its code (`Q12 ...`), and approve or decline a proposal with the
  exact line `同意 proposal <id>` / `拒绝 proposal <id>` (a few kinds, such as loosening a
  connection's egress guard, are approvable only on the dashboard);
- send photos, PDFs and office documents for it to read, set reminders and get a daily brief, and
  use its connections (web search, image generation, documents, a browser) - a connection tool
  marked outward (every new tool is, unless its server declares it read-only; you can untick it)
  asks you to confirm first;
- let it answer in bound family group chats, where it is told to answer from public projects,
  family memory and shared shopping and to-do lists only, never from your private conversation,
  and code checks each reply for live binding codes, private project names and host paths before it is posted.

What stays on the dashboard is setup and the sensitive switches: binding accounts, the WeChat QR,
connections and their per-tool permissions, and the capabilities panel. Standalone, without a
backend, you talk to the steward in DSH's web app (and, with `channels: true`, on Slack and
WeChat), and you are the bridge to the directors: there is no handoff, no connections and no
dashboard. The full rationale is in
[Three levels, and why](../integrations/dsh-director/README.md#three-levels-and-why).

It is published on npm as [`aitelier-dsh-director`](https://www.npmjs.com/package/aitelier-dsh-director)
(MIT), as a DSH bundle:

```bash
npm install -g @deepseek-ai/dsh@0.3.0-rc.2 pnpm
dsh plugin --profile director add aitelier-dsh-director
```

Then write the profile's own patch (where it keeps its files, which model it and its workers use)
and start it with `dsh --profile director`. Any model behind an OpenAI-compatible endpoint works,
including one on your own machine; it must handle tool calls well. Linux only; it needs python3
with PyYAML and git. Everything - the profile patch, another model, talking to a steward, what to
check when nothing happens - is in
[integrations/dsh-director/README.md](../integrations/dsh-director/README.md).

For DSH's plugin market (the optional *Custom plugin markets* bundle, *Discover* tab), add this
index: `https://raw.githubusercontent.com/linxuhao/AItelier/main/market/index.json`.
