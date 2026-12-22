// The adapter for DSH: a cordis plugin in the process of the sessions themselves.
import { randomUUID } from 'node:crypto'
import { readFile } from 'node:fs/promises'

import { useBackend } from '../../core/backend'
import { Driver, Live, problem, REASON, TOOLS } from '../../core/driver'
import { names } from '../../core/host'
import { backendSetting, nodeHost, SETTING_TEXT } from '../../node/host'

export const name = 'aitelier-driver'
export const inject = ['agents', 'tools']

/** The source kind of every message this plugin adds. */
const SOURCE = 'aitelier-driver'
/** Precedence of packaged skills in DSH. */
const BUNDLED_SKILL_RANK = 600

names.setting = SETTING_TEXT
names.connect = (url, driver) => [
  'Connect AItelier\'s MCP server as the same driver. In the profile\'s cordis.patch.yml ($DSH_HOME/profiles/<profile>/):',
  '- insert:',
  '    - id: mcp-aitelier',
  '      name: "@deepseek-ai/dsh-mcp-client"',
  '      config:',
  '        serverName: aitelier',
  '        transport: streamable-http',
  `        url: ${url}/mcp`,
  '        headers:',
  '          X-AItelier-Driver-Token: !!js process.env.AITELIER_DRIVER_TOKEN',
  'Then start DSH with the token in that variable:',
  `AITELIER_DRIVER_TOKEN="$(cat ~/.aitelier-drivers/${driver}.token)" dsh --profile <profile>`,
].join('\n')

type Message = { id: string; role: 'user'; content: readonly { type: string; text?: string }[]; source?: { kind: string } }
type Agent = {
  session: { id: string; header: { origin?: string; cwd?: string }; append?(type: string, data: unknown, options: unknown): unknown }
  status: 'idle' | 'running'
  ctx: any
  steer(message: Message): void
}
type Decision = { kind: string; messages?: Message[] }
type Open = { driver: Driver; agent: Agent; isBriefed: boolean }

const message = (text: string): Message => Object.freeze({
  id: randomUUID(), role: 'user' as const, content: Object.freeze([Object.freeze({ type: 'text', text })]), source: Object.freeze({ kind: SOURCE }),
})
const isChild = (agent: Agent): boolean => agent.session.header.origin === 'subagent'

export function apply(ctx: any): void {
  const open = new Map<string, Open>()
  const warn = (error: unknown): void => ctx.logger?.warn?.(`aitelier-driver: ${error instanceof Error ? error.stack : error}`)

  /** The driver of a main session, as the settings stand now. */
  async function at(agent: Agent): Promise<Open | undefined> {
    useBackend(await backendSetting())
    return open.get(agent.session.id)
  }

  function start(agent: Agent): Open {
    const { id } = agent.session
    const here: Open = {
      agent, isBriefed: false,
      driver: new Driver({
        io: nodeHost({ id: async () => (open.get(id) === here ? id : ''), cwd: async () => agent.session.header.cwd ?? process.cwd() }),
        isIdle: async () => agent.status === 'idle',
        deliver: async text => ctx.agents.withoutInitiator(() => agent.steer(message(text))),
        isLoopHere: true,
        show: async () => undefined,
        offerTools: async () => undefined,
        briefed: { get: async () => (here.isBriefed ? id : ''), set: async session => { here.isBriefed = Boolean(session) } },
        hasStateTools: async () => undefined,
      }, new Live()),
    }
    open.set(id, here)
    return here
  }

  ctx.on('agent/created', async ({ agent }: { agent: Agent }) => {
    if (isChild(agent)) return
    const { driver } = start(agent)
    try {
      for (const [tool, description] of Object.entries(TOOLS)) {
        agent.ctx.tools.register({
          name: tool, description, parameters: REASON,
          output: {
            schema: { type: 'object', properties: { text: { type: 'string' } }, required: ['text'] },
            render: (_: unknown, value: any) => [{ type: 'text', text: String(value?.text ?? '') }],
          },
          async execute(input: unknown) {
            await at(agent)
            const { text, isRefused } = await driver.tool(tool, input)
            if (isRefused) throw new Error(text)
            return { text }
          },
        })
      }
      await at(agent)
      await driver.activate()
    } catch (error) {
      warn(error)
    }
  })
  ctx.on('agent/disposed', ({ agent }: { agent: Agent }) => {
    if (open.get(agent.session.id)?.agent === agent) open.delete(agent.session.id)
  })

  ctx.on('agent/pre-step', async ({ agent, signal }: { agent: Agent; signal?: AbortSignal }, next: () => Promise<Decision>) => {
    const decision = await next()
    if (decision.kind !== 'enter' || signal?.aborted) return decision
    const here = isChild(agent) ? undefined : await at(agent)
    const isHuman = (decision.messages ?? []).some(m => (m.source?.kind ?? 'user') === 'user')
    if (!here || (!isHuman && here.isBriefed)) return decision
    const extra = await here.driver.withPrompt(isHuman)
    return extra.length ? { ...decision, messages: [...(decision.messages ?? []), message(extra.join('\n\n'))] } : decision
  })

  // A compaction drops the brief. One in the middle of a step brings it back with the request that follows.
  ctx.on('session/event', (session: Agent['session'], event: { type: string; data?: { error?: unknown } }) => {
    const here = open.get(session.id)
    if (here && event.type === 'compaction/end' && !event.data?.error) here.isBriefed = false
  })
  ctx.on('agent/request', async ({ agent }: { agent: Agent }, next: () => Promise<unknown>) => {
    const config = await next()
    const here = isChild(agent) ? undefined : await at(agent)
    if (!here || here.isBriefed || !agent.session.append) return config
    const text = await here.driver.withPrompt(false)
    if (!text.length) return config
    try {
      await agent.session.append('user/message', message(text.join('\n\n')), { surfaceOp: 'append' })
    } catch (error) {
      // The next prompt carries it.
      here.isBriefed = false
      warn(error)
    }
    return config
  })

  // /driver and the skill, once the profile has what they hang on (cordis has no optional inject).
  ctx.inject(['commands'], (sub: any) => sub.commands.register({
    name: 'driver',
    description: 'AItelier driver: identity, letter switch, status',
    input: { hint: '[bind|listen|pause|stop|list]' },
    async handler({ agent, rawInput }: { agent: Agent; rawInput: string }) {
      const here = isChild(agent) ? undefined : await at(agent)
      if (!here) return { kind: 'error', text: '/driver belongs to the main session, not to a subagent.' }
      try {
        const { text, context } = await here.driver.command(rawInput, true)
        // The next step carries the brief.
        if (context) here.isBriefed = false
        return { kind: 'success', text }
      } catch (error) {
        return { kind: 'error', text: problem(error) }
      }
    },
  }))
  ctx.inject(['skills'], (sub: any) => sub.skills.registerProvider(() => ({
    name: SOURCE,
    async list() {
      const { head } = await skill()
      return [{ ...head, provider: SOURCE, source: 'bundled', rank: BUNDLED_SKILL_RANK, locator: SKILL }]
    },
    async get() {
      const { head, body } = await skill()
      return { ...head, provider: SOURCE, source: 'bundled', content: body }
    },
  })))
}

const SKILL = new URL('../skills/release-check/SKILL.md', import.meta.url)
async function skill(): Promise<{ head: { name: string; description: string; invocation: object }; body: string }> {
  const [, front = '', body = ''] = /^---\n([\s\S]*?)\n---\n([\s\S]*)$/.exec(await readFile(SKILL, 'utf8')) ?? []
  const field = (key: string): string => new RegExp(`^${key}: (.*)$`, 'm').exec(front)?.[1] ?? ''
  return { head: { name: field('name'), description: field('description'), invocation: { modelInvocable: true, userInvocable: true } }, body }
}
