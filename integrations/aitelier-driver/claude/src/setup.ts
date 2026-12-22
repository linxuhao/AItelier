// GENERATED from core/setup.ts by scripts/sync-core.mjs. Do not edit: edit core/setup.ts and run npm run sync.
// What must be in place before a session can be a driver: the backend's address, and how to fix each thing missing.
import type { Session } from './switch'

export const DEFAULT_BACKEND = 'http://127.0.0.1:4444'

const TUNNEL = `ssh -N -L 4444:127.0.0.1:4444 <user>@<server>`
const SETTING = 'the plugin\'s backend_url setting (in a terminal: claude plugin install aitelier-driver@aitelier --config backend_url=<address>)'

export type Address = { url: string; why: string }

/** The address without a trailing slash, or why it is refused. The token goes with every request, so it must not cross a network in the clear. */
export function checkAddress(setting: string): Address {
  const text = setting.trim() || DEFAULT_BACKEND
  const [, scheme = '', host = '', port = '', path = ''] = /^(https?):\/\/([a-z0-9.-]+|\[[0-9a-f:]+\])(:\d{1,5})?(\/[^\s?#]*)?$/i.exec(text) ?? []
  if (!host) return { url: '', why: `backend_url must look like ${DEFAULT_BACKEND} or https://aitelier.example.com` }
  const isLoopback = /^(localhost|127(\.\d{1,3}){3}|\[::1\])$/i.test(host)
  if (scheme.toLowerCase() === 'http' && !isLoopback) {
    return { url: '', why: `backend_url is plain http to ${host}: your driver token would cross the network in the clear. Use https, or keep an SSH tunnel open (${TUNNEL}) and set backend_url to ${DEFAULT_BACKEND}` }
  }
  return { url: `${scheme}://${host}${port}`.toLowerCase() + path.replace(/\/+$/, ''), why: '' }
}

/** Why a bound session neither waits nor delivers under the present setting, or an empty string: its cursors belong to one backend. */
export function movedText(s: Session, backend: Address): string {
  if (s.backend === backend.url) return ''
  if (backend.why) return `[driver] No letters are received: ${backend.why}.`
  return `[driver] The backend setting changed: this session was bound at ${s.backend || 'an unrecorded address'}, and backend_url now says ${backend.url}. No letters are received. The human must bind again: /driver bind ${s.driver} ${s.project}${s.letters ? ` --letters ${s.letters}` : ''}`
}

/** What to do about each thing that can be missing, word for word. */
export const FIX = {
  address: `Change ${SETTING}.`,
  down: (url: string): string => [
    'If AItelier runs on this machine, start it in its checkout: docker compose up -d',
    `If it runs on another machine, keep a tunnel to it open: ${TUNNEL}`,
    `If it has another address, change ${SETTING}; it is ${url} now.`,
  ].join('\n'),
  off: [
    'On the server, in the AItelier checkout:',
    '1. Create the secret that protects the tokens, unless that file is there already (a new one ends every token):',
    '   mkdir -p -m 700 ~/.aitelier-secrets',
    '   python3 -c "import secrets; print(secrets.token_urlsafe(48))" > ~/.aitelier-secrets/AITELIER_DRIVER_TOKEN_PEPPER',
    '   chmod 600 ~/.aitelier-secrets/AITELIER_DRIVER_TOKEN_PEPPER',
    '2. Put AITELIER_DRIVER_IDENTITY=on in .env. Registering a driver also needs AITELIER_ADMIN_TOKEN there: any long random text, if you have none.',
    '3. Restart the backend: docker compose up -d',
    'See docs/driver-identity.md there.',
  ].join('\n'),
  token: (driver: string): string => [
    'On the server, in the AItelier checkout, register the driver:',
    `python3 scripts/driver_token.py self-register ${driver} --display-name "<name>" --host-label "<this machine>"`,
    `It writes ~/.aitelier-drivers/${driver}.token there. If this session runs on another machine, copy that file to the same place here, readable by you alone (chmod 600).`,
  ].join('\n'),
  refused: (driver: string): string => [
    'One of these is so:',
    `- the token was replaced, or ${driver} was suspended. A new token, which ends the old one: python3 scripts/driver_token.py self-register ${driver} --rotate`,
    '- driver identity was turned off on the backend (AITELIER_DRIVER_IDENTITY)',
    '- the address goes through Cloudflare, where AItelier accepts no driver token. Use an SSH tunnel.',
  ].join('\n'),
  old: 'Update AItelier in its checkout (git pull, then docker compose up -d --build), and check that backend_url is an AItelier backend.',
  /** The helper reads the token file whenever the session connects, so the token stays out of the shell history and the configuration. */
  tools: (url: string, driver: string): string => [
    'Without them this session can receive letters but not acknowledge them or work on the State DAG.',
    'Connect AItelier\'s MCP server as the same driver, in a terminal, then start the session again:',
    'claude mcp add-json --scope user aitelier - <<\'EOF\'',
    `{"type":"http","url":"${url}/mcp","headersHelper":"printf '{\\"X-AItelier-Driver-Token\\":\\"%s\\"}' \\"$(cat ~/.aitelier-drivers/${driver}.token)\\""}`,
    'EOF',
  ].join('\n'),
}

/** One thing a driver session needs. `ok: undefined` means it cannot be told yet. */
export type Step = { ok: boolean | undefined; text: string; fix?: string }

/** The guide of an unbound session: what is there, then the first thing missing and its fix, then the bind command once binding can work. */
export function guideText(steps: readonly Step[], canBind: boolean, drivers: readonly string[]): string {
  const missing = steps.findIndex(s => s.ok === false)
  const shown = missing < 0 ? steps : steps.slice(0, missing + 1)
  return [
    'This session is not bound to an AItelier driver. A driver needs, in this order:',
    ...shown.map((s, i) => `${i + 1}. ${s.ok ? 'ok' : s.ok === false ? 'MISSING' : 'not known yet'}: ${s.text}`),
    ...(missing < 0 ? [] : ['', steps[missing]!.fix ?? '']),
    ...(canBind ? ['', `${missing < 0 ? 'Bind this session' : 'Binding already works'}: /driver bind ${drivers.length === 1 ? drivers[0] : '<driver>'} <project>`] : ['', 'Then type /driver again.']),
  ].join('\n')
}
