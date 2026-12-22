// What both of the plugin's processes on Codex know about it.
import { names } from '../../core/host'
import { SETTING_TEXT } from '../../node/host'

export const HARNESS = 'codex'
export const WAKE_MARK = '[driver '

export function useCodexNames(): void {
  names.command = '$driver'
  names.setting = SETTING_TEXT
  names.connect = (url, driver) => [
    'Connect AItelier\'s MCP server as the same driver. In ~/.codex/config.toml:',
    '[mcp_servers.aitelier]',
    `url = "${url}/mcp"`,
    'env_http_headers = { "X-AItelier-Driver-Token" = "AITELIER_DRIVER_TOKEN" }',
    'Then start Codex with the token in that variable:',
    `AITELIER_DRIVER_TOKEN="$(cat ~/.aitelier-drivers/${driver}.token)" codex`,
  ].join('\n')
}

/** What follows $driver when the whole prompt is that command; undefined for any other prompt. The menu inserts the plugin's name as well, or a link. */
export function commandArgs(prompt: string): string | undefined {
  const found = /^(?:\$(?:aitelier-driver:)?driver|\[\$(?:aitelier-driver:)?driver\]\([^)\n]*\))(?:[ \t]+([^\n]*))?$/.exec(prompt.trim())
  return found ? found[1] ?? '' : undefined
}
