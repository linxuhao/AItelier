// A harness in a terminal of its own, as the human sees it: only there is a session idle and open.
import { execFileSync } from 'node:child_process'

export const sleep = ms => new Promise(done => setTimeout(done, ms))

export async function until(what, check, seconds = 20) {
  for (const end = Date.now() + seconds * 1000; ;) {
    const found = await check()
    if (found) return found
    if (Date.now() > end) throw new Error(`not within ${seconds} s: ${what}`)
    await sleep(200)
  }
}

export function terminal(name, cwd, env, argv) {
  const tmux = (...args) => execFileSync('tmux', ['-L', name, ...args], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] })
  const start = more => tmux('-f', '/dev/null', 'new-session', '-d', '-s', 't', '-x', '180', '-y', '60', '-c', cwd,
    ...Object.entries(env).flatMap(([k, v]) => ['-e', `${k}=${v}`]), ...argv, ...more)
  return {
    start: (...more) => start(more),
    screen: () => { try { return tmux('capture-pane', '-p', '-S', '-300', '-t', 't') } catch { return '' } },
    async type(text) {
      tmux('send-keys', '-t', 't', '-l', text)
      await sleep(400)
      tmux('send-keys', '-t', 't', 'Enter')
    },
    key: k => tmux('send-keys', '-t', 't', k),
    stop() {
      try { tmux('kill-server') } catch {}
      // It answers before it has ended, and a session started meanwhile would go down with it.
      for (let tries = 0; tries < 50; tries++) {
        try { tmux('list-sessions') } catch { return }
        execFileSync('sleep', ['0.1'])
      }
    },
  }
}
