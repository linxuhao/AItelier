// The adapter for Claude Code: engine events, the band and the tools around the core in ../src.
import { atom, read, update, type EngineInterface, type Register } from 'claude-code'

import { useBackend } from '../src/backend'
import { Driver, Live, problem, REASON, TOOLS } from '../src/driver'
import { names, type Harness } from '../src/host'
import { isBound } from '../src/switch'
import { toView, type View } from '../src/text'

type $ = EngineInterface

const HUMAN_ORIGINS = new Set(['composer', 'bridge', 'sdk'])
const BRIEFED = { plugin: 'aitelier-driver', key: 'briefed' } as const
const viewAtom = atom({ plugin: 'aitelier-driver', key: 'view' } as const, null as View | null, { shape: 'view-1' })

names.setting = 'the plugin\'s backend_url setting (in a terminal: claude plugin install aitelier-driver@aitelier --config backend_url=<address>)'
/** The helper reads the token file whenever the session connects, so the token stays out of the shell history and the configuration. */
names.connect = (url, driver) => [
  'Connect AItelier\'s MCP server as the same driver, in a terminal, then start the session again:',
  'claude mcp add-json --scope user aitelier - <<\'EOF\'',
  `{"type":"http","url":"${url}/mcp","headersHelper":"printf '{\\"X-AItelier-Driver-Token\\":\\"%s\\"}' \\"$(cat ~/.aitelier-drivers/${driver}.token)\\""}`,
  'EOF',
].join('\n')

// Module state: a reload starts it over.
const live = new Live()
/** What `session.state` last said. The engine takes each load for idle, and raises it again if it is not. */
let status = 'idle'
/** Whether a turn of the main conversation runs; undefined until this load has heard one begin or end. */
let isInTurn: boolean | undefined
/** The session that was offered the tools. */
let toolsFor = ''

const harness = ($: $): Harness => ({
  // The engine takes `$` only spelled out call by call.
  io: {
    // Windows sets USERPROFILE.
    home: async () => (await $.env.get('HOME')) || (await $.env.get('USERPROFILE')) || '',
    clock: { now: () => $.clock.now(), sleep: ms => $.clock.sleep(ms), after: (ms, run) => $.clock.after(ms, run) },
    fs: {
      exists: path => $.fs.exists(path), list: path => $.fs.list(path), read: path => $.fs.read(path), stat: path => $.fs.stat(path),
      write: (path, text, options) => $.fs.write(path, text, options),
    },
    http: {
      // As a stream: a turn does not end for the next prompt while a `fetch` is open, and the wait for
      // letters is open nearly always, so the human's words waited up to 50 s (measured on 2.1.354 and 2.1.355).
      async fetch(url, init) {
        const feed = $.http.stream(url, init)
        let text = ''
        for await (const piece of feed) text += piece.text
        const { ok, status } = await feed.result
        return { ok, status, text }
      },
    },
    session: { id: () => $.session.id(), cwd: () => $.session.cwd() },
  },
  // Background agents and workflows keep the session `busy` after the turn has ended; a prompt
  // submitted then starts its turn at once, and one submitted during a /compact right after it (measured on 2.1.355).
  isIdle: async () => status === 'idle' || (status === 'busy' && isInTurn === false),
  isLoopHere: true,
  async deliver(text) {
    const entered = await $.prompt.submit({ text })
    if (entered.drop !== undefined) throw new Error('dropped')
  },
  async show(s, trouble) {
    const view = isBound(s) ? toView(s, await $.clock.now(), trouble) : null
    await update($, viewAtom, () => view)
  },
  async offerTools(session) {
    if (toolsFor === session) return
    for (const [name, description] of Object.entries(TOOLS)) await $.tool.register({ name, isDeferred: false, inputSchema: REASON, description })
    toolsFor = session
  },
  briefed: {
    get: async () => (await $.state.get(BRIEFED)).value ?? '',
    set: async session => void await $.state.set(BRIEFED, session),
  },
  async hasStateTools() {
    const tools = (await $.tool.list()).map(t => t.name)
    return ['read', 'write'].every(verb => tools.some(n => n.endsWith(`state_graph_${verb}`)))
  },
})
const driver = ($: $): Driver => new Driver(harness($), live)

async function activate($: $): Promise<void> {
  toolsFor = ''
  await driver($).activate().catch(error => $.ui.toast(`aitelier-driver: ${problem(error)}`))
}

async function runTool($: $, call: { agentId?: string }, name: string) {
  if (call.agentId) return { deny: 'The letter switch belongs to the main session: a subagent cannot use it.' }
  const answer = await driver($).tool(name, call)
  return answer.isRefused ? { deny: answer.text } : { result: answer.text }
}

export const register: Register = (on, options) => {
  useBackend(options.backend_url)

  on('session.start', async ($, e, next) => {
    const ran = await next(e)
    await $.command.register({
      name: 'driver', immediate: true,
      description: 'AItelier driver: identity, letter switch, status',
      argumentHint: '[bind|listen|pause|stop|list]',
    })
    await activate($)
    return ran
  })

  on('session.end', async ($, e, next) => {
    await driver($).forgetBrief().catch(() => undefined)
    return next(e)
  })

  on('session.load', async ($, e, next) => {
    const ran = await next(e)
    if (ran.skip !== undefined) return ran
    await driver($).forgetBrief().catch(() => undefined)
    await activate($)
    return ran
  })

  on('session.state', async ($, e, next) => {
    status = e.status
    return next(e)
  })

  // A subagent's turns raise both as well.
  on('turn.start', async ($, e, next) => {
    if (!e.agentId) isInTurn = true
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (!e.agentId) isInTurn = false
    return next(e)
  })

  on('prompt.submit', async ($, e, next) => {
    if (e.command || e.isMeta) return next(e)
    const extra = await driver($).withPrompt(HUMAN_ORIGINS.has(e.origin?.kind))
    return next(extra.length ? { ...e, context: [...(e.context ?? []), ...extra] } : e)
  })

  on('session.compact', async ($, e, next) => {
    const ran = await next(e)
    if (e.agentId || e.trigger === 'precompute' || !ran.messages) return ran
    try {
      const text = await driver($).afterCompaction()
      return text ? { ...ran, messages: [...ran.messages, { role: 'user' as const, text, toolUses: [] }] } : ran
    } catch {
      return ran
    }
  })

  on('tool.run', { tool: 'mcp__aitelier-driver__driver_listen' }, ($, e) => runTool($, e, 'driver_listen'))
  on('tool.run', { tool: 'mcp__aitelier-driver__driver_pause' }, ($, e) => runTool($, e, 'driver_pause'))

  // The switch is the main session's: a subagent is not offered it.
  on('tool.offer', async (_, e, next) => {
    const name = String((e as { tool?: string }).tool ?? '')
    return e.agentId && name.startsWith('mcp__aitelier-driver__') ? { isOffered: false } : next(e)
  })

  on('command.run', { command: 'driver' }, async ($, e) =>
    driver($).command(e.args, HUMAN_ORIGINS.has(e.origin?.kind)).catch(error => ({ text: problem(error) })))

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const view = await read($, viewAtom)
    if (!view || e.props.hasSurvey) return next(e)
    const { Box, Text, Button } = $.ui.resolve(e)
    const press = async () => {
      const text = view.isOn ? await driver($).close('human', 'the button') : (await driver($).open('human', false, 'the button')).text
      $.ui.toast(text.split('\n')[0]!)
    }
    return (
      <Box gap={1}>
        <Text dimColor>{view.line}</Text>
        <Button key="switch" label={view.isOn ? 'Pause' : 'Receive'} plain onPress={press} />
      </Box>
    )
  })
}
