// dist/hook.mjs: every hook event of a Codex session.
import { hookDriver, runCommand, runHook } from '../../node/hook'
import { clearSent, dropMemo, readMemo } from '../../node/memo'
import { commandArgs, HARNESS, useCodexNames, WAKE_MARK } from './codex'

type Input = { hook_event_name: string; session_id: string; cwd?: string; prompt?: string }

/** Codex's settings folder, which its MCP processes are not told: the plugin is installed inside it. */
const codexHome = (): string =>
  process.env.CODEX_HOME || (/^(.*)[\\/]plugins[\\/]cache[\\/]/.exec(process.env.PLUGIN_ROOT ?? '')?.[1] ?? '')

const context = (event: string, parts: string[]): object | undefined =>
  parts.length ? { hookSpecificOutput: { hookEventName: event, additionalContext: parts.join('\n\n') } } : undefined

useCodexNames()
await runHook<Input>(HARNESS, async e => {
  const session = e.session_id
  if (e.hook_event_name === 'SessionEnd') {
    await dropMemo(HARNESS, session)
    await clearSent(HARNESS, session)
    return undefined
  }
  const isStart = e.hook_event_name === 'SessionStart'
  const old = isStart ? undefined : await readMemo(HARNESS, session)
  const memo = { session, cwd: e.cwd ?? '', owner: process.ppid, home: codexHome(), isBriefed: old?.isBriefed ?? false, told: old?.told ?? '', step: 0, briefStep: 0 }
  const driver = hookDriver(HARNESS, memo)
  await clearSent(HARNESS, session)
  // At a start, a reopening, a clear and after a compaction the conversation may not hold the brief.
  if (isStart) {
    await driver.activate()
    return context('SessionStart', await driver.withPrompt(false))
  }
  const prompt = e.prompt ?? ''
  const args = commandArgs(prompt)
  if (args !== undefined) return { decision: 'block', reason: await runCommand(driver, args) }
  return context('UserPromptSubmit', await driver.withPrompt(!prompt.startsWith(WAKE_MARK)))
})
