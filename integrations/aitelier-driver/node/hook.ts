// What the hook processes of a harness have in common: one event in, at most one answer out.
import { appendFile, mkdir } from 'node:fs/promises'
import { join } from 'node:path'

import { useBackend } from '../core/backend'
import { Driver, Live, problem } from '../core/driver'
import { backendSetting, nodeHost, stateDir } from './host'
import { writeMemo, type Memo } from './memo'

/** The driver as one hook process sees it. The loop runs in another process, and what this one learns goes into the memo. */
export function hookDriver(harness: string, memo: Memo): Driver {
  const live = new Live()
  live.told = memo.told
  const save = (): Promise<void> => writeMemo(harness, Object.assign(memo, { told: live.told }))
  return new Driver({
    io: nodeHost({ id: async () => memo.session, cwd: async () => memo.cwd }),
    isIdle: async () => true,
    deliver: async () => { throw new Error('a hook delivers nothing') },
    isLoopHere: false,
    show: save,
    offerTools: async () => undefined,
    briefed: {
      get: async () => (memo.isBriefed ? memo.session : ''),
      set: async session => { memo.isBriefed = Boolean(session); await save() },
    },
    hasStateTools: async () => undefined,
  }, live)
}

/** What the human reads after a command, and the brief it owes: the next prompt carries that one. */
export async function runCommand(driver: Driver, args: string): Promise<string> {
  try {
    const { text, context } = await driver.command(args, true)
    if (context) await driver.forgetBrief()
    return text
  } catch (error) {
    return problem(error)
  }
}

/** Runs one hook. Its failure goes to a log and never stops the human's work. */
export async function runHook<T>(harness: string, handle: (input: T) => Promise<object | undefined>): Promise<void> {
  try {
    let text = ''
    for await (const chunk of process.stdin) text += chunk
    useBackend(await backendSetting())
    const answer = await handle(JSON.parse(text) as T)
    process.stdout.write(JSON.stringify(answer ?? {}))
  } catch (error) {
    process.stdout.write('{}')
    await mkdir(stateDir(), { recursive: true, mode: 0o700 })
      .then(() => appendFile(join(stateDir(), 'errors.log'), `${new Date().toISOString()} ${harness}: ${String((error as Error)?.stack ?? error).slice(0, 800)}\n`))
      .catch(() => undefined)
  }
}
