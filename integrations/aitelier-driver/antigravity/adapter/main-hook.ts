// dist/hook.mjs: runs before every call of the model.
import { open } from 'node:fs/promises'

import { readSession } from '../../core/files'
import { nodeHost } from '../../node/host'
import { hookDriver, runCommand, runHook } from '../../node/hook'
import { clearSent, readMemo, writeMemo } from '../../node/memo'
import { HARNESS, hasListener, startText, useAntigravityNames } from './antigravity'

type Input = { conversationId: string; rootConversationId?: string; transcriptPath: string; invocationNum: number; lastUserInput?: string; cwd?: string }

const TAIL = 4_000_000

/** The steps at the end of the transcript, oldest first. */
async function lastSteps(path: string): Promise<{ step_index: number; type: string }[]> {
  const file = await open(path, 'r')
  try {
    const { size } = await file.stat()
    const from = Math.max(0, size - TAIL)
    const { buffer, bytesRead } = await file.read(Buffer.alloc(size - from), 0, size - from, from)
    const lines = buffer.toString('utf8', 0, bytesRead).split('\n')
    if (from) lines.shift()
    return lines.flatMap(l => { try { return [JSON.parse(l)] } catch { return [] } })
  } finally {
    await file.close()
  }
}

/** What follows /driver when the whole prompt is that command. The menu puts the plugin's name before it. */
function commandArgs(prompt: string): string | undefined {
  const found = /^\/(?:aitelier-driver:)?driver(?:[ \t]+([^\n]*))?$/.exec(prompt.trim())
  return found ? found[1] ?? '' : undefined
}

const inject = (parts: string[]): object | undefined =>
  parts.length ? { injectSteps: [{ systemMessage: { systemMessage: parts.join('\n\n') } }] } : undefined

useAntigravityNames()
await runHook<Input>(HARNESS, async e => {
  const session = e.conversationId
  if (e.rootConversationId && e.rootConversationId !== session) return undefined
  const memo = (await readMemo(HARNESS, session)) ?? { session, cwd: '', owner: 0, home: '', isBriefed: false, told: '', step: -1, briefStep: -1 }
  memo.cwd = e.cwd ?? ''
  const steps = await lastSteps(e.transcriptPath)
  await clearSent(HARNESS, session)
  // A wake comes with the human's old words: only their step tells whether they are new.
  const step = steps.findLast(s => s.type === 'USER_INPUT')?.step_index ?? -1
  const isHuman = step > memo.step
  memo.step = Math.max(step, memo.step)
  // The start of the conversation went into a summary, and the brief with it.
  const summary = steps.findLast(s => s.type === 'CHECKPOINT')?.step_index ?? -1
  if (summary > memo.briefStep) memo.isBriefed = false
  if (!isHuman && e.invocationNum > 0 && memo.isBriefed) return undefined
  const driver = hookDriver(HARNESS, memo)
  const args = isHuman ? commandArgs(e.lastUserInput ?? '') : undefined
  const text = args === undefined ? '' : await runCommand(driver, args)
  const wasBriefed = memo.isBriefed
  const extra = args === undefined ? await driver.withPrompt(isHuman) : []
  if (!wasBriefed && memo.isBriefed) memo.briefStep = steps.at(-1)?.step_index ?? step
  await writeMemo(HARNESS, memo)
  const isOpen = (await readSession(nodeHost({ id: async () => session, cwd: async () => memo.cwd }), session))?.mode === 'on'
  if (isOpen && !(await hasListener(session))) {
    if (args !== undefined) extra.push(`The human typed the command /driver ${args}, and the plugin carried it out. Tell them this: ${text}`)
    extra.push(startText(session))
    return inject(extra)
  }
  if (args !== undefined) return { injectSteps: [{ errorMessage: { userMessage: text } }], terminationBehavior: 'terminate' }
  return inject(extra)
})
