// What the plugin's processes on Antigravity know about it.
//
// Only commands that the session itself runs are told how to send it a message, so the wait loop lives
// in one that the model starts in the background: dist/listen.mjs. It stays for as long as Antigravity
// runs, also while the letters are closed, so that they can be opened again without the model.
import { readFile, stat } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { names } from '../../core/host'
import { replace, SETTING_TEXT, stateDir } from '../../node/host'

export const HARNESS = 'antigravity'

export function useAntigravityNames(): void {
  names.setting = SETTING_TEXT
  names.connect = (url, driver) => [
    'Connect AItelier\'s MCP server as the same driver. In ~/.gemini/config/mcp_config.json, a file only you may read (chmod 600):',
    `{"mcpServers": {"aitelier": {"serverUrl": "${url}/mcp", "headers": {"X-AItelier-Driver-Token": "<the text in ~/.aitelier-drivers/${driver}.token>"}}}}`,
    'Then start the session again.',
  ].join('\n')
}

const listenerPath = (session: string): string => join(stateDir(), HARNESS, `${session}.listener`)
export const nameListener = (session: string): Promise<void> => replace(listenerPath(session), String(process.pid))

export async function hasListener(session: string): Promise<boolean> {
  try {
    process.kill(Number(await readFile(listenerPath(session), 'utf8')), 0)
    // A process that has the number of an ended one says nothing: a listener touches its file.
    return Date.now() - (await stat(listenerPath(session))).mtimeMs < 30_000
  } catch {
    return false
  }
}

export const startText = (session: string): string => [
  'Letters reach this session through a background command that is not running yet. Start it now with run_command, with IsDaemon true and WaitMsBeforeAsync 500, exactly as it stands, and do not wait for it:',
  `node "${join(dirname(fileURLToPath(import.meta.url)), 'listen.mjs')}" ${session}`,
].join('\n')
