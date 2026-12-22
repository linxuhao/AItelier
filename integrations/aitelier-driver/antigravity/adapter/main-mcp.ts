// dist/mcp.mjs: the two tools.
import { useBackend } from '../../core/backend'
import { hookDriver } from '../../node/hook'
import { backendSetting } from '../../node/host'
import { serve } from '../../node/mcp'
import { readMemo } from '../../node/memo'
import { HARNESS, hasListener, startText, useAntigravityNames } from './antigravity'
import { version } from '../plugin.json'

useAntigravityNames()
serve(version, async ({ name, input, meta }) => {
  const session = String(meta['antigravity.google/conversation_id'] ?? '')
  const root = String(meta['antigravity.google/root_conversation_id'] ?? session)
  if (!session) return { text: 'This Antigravity does not say which session calls, so the letter switch cannot be used from here.', isRefused: true }
  if (root !== session) return { text: 'The letter switch belongs to the main session: a subagent cannot use it.', isRefused: true }
  const memo = await readMemo(HARNESS, session)
  if (!memo) return { text: 'The plugin\'s hook has not run in this session: the human has to enable it, see /hooks.', isRefused: true }
  useBackend(await backendSetting())
  const answer = await hookDriver(HARNESS, memo).tool(name, input)
  if (name !== 'driver_listen' || answer.isRefused || (await hasListener(session))) return answer
  return { ...answer, text: `${answer.text}\n\n${startText(session)}` }
})
