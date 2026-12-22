// dist/listen.mjs <conversation>: the wait loop of one session, started by its model as a background command.
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'

import { useBackend } from '../../core/backend'
import { ID } from '../../core/command'
import { Driver, Live } from '../../core/driver'
import { backendSetting, nodeHost } from '../../node/host'
import { clearSent, isUnderWay, markSent, readMemo } from '../../node/memo'
import { HARNESS, claimListener, useAntigravityNames } from './antigravity'

const run = promisify(execFile)
const LOOK_MS = 3000
const session = process.argv[2] ?? ''
const cli = process.env.ANTIGRAVITY_AGENTAPI_EXE
if (!ID.test(session) || !cli) {
  console.error('Only a session of Antigravity can start this, as a command of its own.')
  process.exit(1)
}
if (!(await claimListener(session))) process.exit(0)

const live = new Live()
const driver = new Driver({
  io: nodeHost({ id: async () => session, cwd: async () => (await readMemo(HARNESS, session))?.cwd ?? '' }),
  isIdle: async () => !(await isUnderWay(HARNESS, session)),
  async deliver(text) {
    await markSent(HARNESS, session)
    await run(cli, ['agentapi', 'send-message', '--title=AItelier', session, text], { timeout: 60_000 }).catch(async error => {
      await clearSent(HARNESS, session)
      throw error
    })
  },
  isLoopHere: true,
  show: async () => undefined,
  offerTools: async () => undefined,
  // The hook brings the brief.
  briefed: { get: async () => session, set: async () => undefined },
  hasStateTools: async () => undefined,
}, live)

useAntigravityNames()
const parent = process.ppid
useBackend(await backendSetting())
// The one before this is gone, though the session may still name its loop.
await driver.activate().catch(() => undefined)
for (;;) {
  // Antigravity ended, or another listener took over while this one stood still.
  if (process.ppid !== parent || !(await claimListener(session))) process.exit(0)
  useBackend(await backendSetting())
  if (!live.loops.has(session)) await driver.adopt().catch(() => undefined)
  await new Promise(done => setTimeout(done, LOOK_MS))
}
