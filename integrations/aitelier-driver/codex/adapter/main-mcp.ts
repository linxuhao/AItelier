// dist/mcp.mjs: the two tools, and the wait loops of the sessions that are open in this Codex process.
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'

import { useBackend } from '../../core/backend'
import { Driver, Live } from '../../core/driver'
import { backendSetting, nodeHost } from '../../node/host'
import { serve } from '../../node/mcp'
import { allMemos, clearSent, isUnderWay, markSent, readMemo } from '../../node/memo'
import { HARNESS, useCodexNames } from './codex'
import { version } from '../.codex-plugin/plugin.json'

const run = promisify(execFile)
const SCAN_MS = 3000
const live = new Live()

/** Sessions of other Codex processes have other owners: hooks and MCP servers are children of the same one. */
const isOpenHere = async (session: string): Promise<boolean> => (await readMemo(HARNESS, session))?.owner === process.ppid

async function wake(session: string, message: string): Promise<void> {
  const home = (await readMemo(HARNESS, session))?.home
  await markSent(HARNESS, session)
  await run('codex', ['queue', '--thread', session, '--resume', '--message', message], {
    timeout: 60_000, env: { ...process.env, ...(home ? { CODEX_HOME: home } : {}) },
  }).catch(async error => {
    await clearSent(HARNESS, session)
    throw error
  })
}

const driverOf = (session: string): Driver => new Driver({
  io: nodeHost({
    id: async () => ((await isOpenHere(session)) ? session : ''),
    cwd: async () => (await readMemo(HARNESS, session))?.cwd ?? '',
  }),
  // Codex holds a queued message until the turn that runs is over; a second one would become a turn of its own.
  isIdle: async () => !(await isUnderWay(HARNESS, session)),
  deliver: message => wake(session, message),
  isLoopHere: true,
  show: async () => undefined,
  offerTools: async () => undefined,
  // The hooks bring the brief.
  briefed: { get: async () => session, set: async () => undefined },
  hasStateTools: async () => undefined,
}, live)

useCodexNames()
serve(version, async ({ name, input, meta }) => {
  const turn = typeof meta['x-codex-turn-metadata'] === 'string' ? JSON.parse(meta['x-codex-turn-metadata']) : meta['x-codex-turn-metadata'] ?? {}
  const session = String(meta.sessionId ?? turn.session_id ?? '')
  const thread = String(meta.threadId ?? turn.thread_id ?? session)
  if (!session) return { text: 'This Codex does not say which session calls, so the letter switch cannot be used from here.', isRefused: true }
  if (thread !== session) return { text: 'The letter switch belongs to the main session: a subagent cannot use it.', isRefused: true }
  if (!(await isOpenHere(session))) return { text: 'The plugin\'s hooks have not run in this session. The human has to trust them: /hooks in Codex, then start the session again.', isRefused: true }
  useBackend(await backendSetting())
  return driverOf(session).tool(name, input)
})

async function scan(): Promise<void> {
  useBackend(await backendSetting())
  for (const { session, owner } of await allMemos(HARNESS)) {
    if (owner === process.ppid && !live.loops.has(session)) await driverOf(session).adopt().catch(() => undefined)
  }
}
const next = (): void => void setTimeout(() => void scan().catch(() => undefined).finally(next), SCAN_MS)
next()
