// The adapter against the engine itself, with a backend, a disk and a clock in memory:
//   claude plugin test claude
import { expect, mock, test } from 'claude-code/testing'

const HOME = '/home/me'
const TOKEN = 'tok-SECRET-0123456789'
const STATE = `${HOME}/.local/state/aitelier-driver`
const START = Date.UTC(2026, 11, 22, 12, 0)
const SECOND = 1000
const A = 'aaaaaaaa-0000-4000-8000-000000000001'
const B = 'bbbbbbbb-0000-4000-8000-000000000002'

/** Everything beneath the plugin, and what reached it. */
function world(on: any) {
  const clock = mock.clock(on, { now: START })
  const w = {
    clock,
    session: A,
    files: new Map<string, { text: string; version: number }>(),
    versions: 0,
    isUp: true,
    /** The backend answers every request with an error that repeats the token. */
    isEchoing: false,
    letters: [] as any[],
    mail: [] as any[],
    events: [] as any[],
    attempts: {} as Record<string, string>,
    claims: [] as any[],
    index: { truncated: false, entries: [{ entry_id: 'e1', assertion: '规则一', landed: '', lifecycle: 'current' }] } as any,
    waits: [] as { at: number; session: string }[],
    openWaits: 0,
    maxOpenWaits: 0,
    requests: [] as any[],
    wakes: [] as string[],
    tools: [] as string[],
    /** Every text the plugin gave to the model, the human or the disk. */
    said: [] as string[],
  }
  const put = (path: string, text: string) => w.files.set(path, { text, version: ++w.versions })
  put(`${HOME}/.aitelier-drivers/d1.token`, `${TOKEN}\n`)
  put(`${HOME}/.aitelier-drivers/stolen.token`, `${TOKEN}\n`)

  on('env.get', () => ({ value: HOME }))
  on('session.id', () => ({ value: w.session }))
  on('session.cwd', () => ({ value: '/work' }))
  on('fs.exists', (_: any, e: any) => ({ value: [...w.files.keys()].some(p => p === e.path || p.startsWith(`${e.path}/`)) }))
  on('fs.stat', (_: any, e: any) => ({ value: { kind: 'file', size: 1, mtimeMs: 0, isLink: false, version: w.files.get(e.path)!.version } }))
  on('fs.read', (_: any, e: any) => ({ value: w.files.get(e.path)!.text }))
  on('fs.list', (_: any, e: any) => ({
    value: [...w.files.keys()].filter(p => p.startsWith(`${e.path}/`)).map(p => ({ name: p.slice(e.path.length + 1), kind: 'file', size: 1, mtimeMs: 0, isLink: false })),
  }))
  on('fs.write', (_: any, e: any) => {
    const version = w.files.get(e.path)?.version ?? 0
    if (e.ifVersion !== undefined && e.ifVersion !== version) return { value: { isSet: false, version } }
    put(e.path, e.text)
    w.said.push(e.text)
    return { value: { isSet: true, version: w.versions } }
  })

  const page = (rows: any[], seq: (r: any) => number, after: number, limit: number) => {
    const found = rows.filter(r => seq(r) > after)
    const shown = found.slice(0, limit)
    const high = Math.max(after, ...rows.map(seq))
    return { shown, total: found.length, next: found.length > limit ? seq(shown.at(-1)) : high }
  }
  const unread = (rows: any[], wanted?: string[]) => (wanted ? rows.filter(r => wanted.includes((r.delivery ?? r).status)) : rows)
  async function answer(action: string, b: any): Promise<any> {
    switch (action) {
      case 'list_driver_messages': {
        if (b.newest) return { messages: w.letters.slice(-1), next_after: w.letters.at(-1)?.seq ?? 0, matched_total: w.letters.length }
        const p = page(unread(w.letters, b.statuses), r => r.seq, b.after, b.limit)
        return { messages: p.shown, next_after: p.next, matched_total: p.total }
      }
      case 'list_director_messages': {
        const p = page(unread(w.mail, b.statuses), r => r.delivery.delivery_seq, b.after, b.limit)
        const high = Math.max(b.after, 0, ...w.mail.map(m => m.delivery.delivery_seq))
        return { result: { items: p.shown, matched_total: p.total, has_more: p.total > p.shown.length, next_after: p.total > p.shown.length ? p.next : high } }
      }
      case 'get_attempt': return { attempt_id: b.attempt_id, owner_driver_id: w.attempts[b.attempt_id] }
      case 'list_claims': return { claims: w.claims }
      case 'driver_note_index': return w.index
      case 'driver_postcompact_guidance': return { projection: '常设一' }
      case 'wait_for_state_change': {
        if (b.timeout_seconds) w.waits.push({ at: clock.now(), session: w.session })
        const until = clock.now() + b.timeout_seconds * SECOND
        for (;;) {
          const events = page(b.attempt_ids ? [] : w.events, r => r.seq, b.after, b.limit)
          const inbox = b.include_driver_inbox ? page(unread(w.letters, ['unread']), r => r.seq, b.inbox_after, 100) : { shown: [], next: b.inbox_after }
          const next_after = Math.max(events.next, ...(b.attempt_ids ? w.events.map(e => e.seq) : [0]))
          const isOut = clock.now() >= until
          if (events.shown.length || inbox.shown.length || isOut) {
            return { events: events.shown, next_after, driver_inbox: inbox.shown, next_inbox_after: inbox.next, timed_out: isOut }
          }
          await clock.sleep(SECOND)
        }
      }
    }
    throw new Error(`no such query: ${action}`)
  }
  on('http.fetch', async (_: any, raw: any) => {
    const e = { url: raw.url, ...raw.init }
    w.requests.push(e)
    if (!w.isUp) throw new Error('connect refused')
    if (w.isEchoing) return { value: { status: 500, ok: false, headers: {}, text: `bad token ${e.headers['X-AItelier-Driver-Token']}` } }
    if (e.headers['X-AItelier-Driver-Token'] !== TOKEN) return { value: { status: 401, ok: false, headers: {}, text: '{}' } }
    const reply = (body: any) => ({ value: { status: 200, ok: true, headers: {}, text: JSON.stringify(body) } })
    if (e.url.endsWith('/api/drivers/me')) return reply({ driver_id: 'd1' })
    const action = e.url.split('/').at(-1)
    const b = JSON.parse(e.body)
    const isWait = action === 'wait_for_state_change' && b.timeout_seconds > 0
    if (isWait) w.maxOpenWaits = Math.max(w.maxOpenWaits, ++w.openWaits)
    try {
      return reply(await answer(action, b))
    } finally {
      if (isWait) w.openWaits--
    }
  })

  on('tool.register', (_: any, e: any) => { w.tools.push(e.name); return { value: { name: `mcp__aitelier-driver__${e.name}` } } })
  on('command.register', (_: any, e: any) => ({ value: { command: e.name } }))
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  on('session.state', (_: any, e: any) => ({ status: e.status }))
  on('session.compact', () => ({ messages: [{ role: 'user', text: 'summary', toolUses: [] }] }))
  on('ui.toast', (_: any, e: any) => { w.said.push(JSON.stringify(e)); return { value: undefined } })
  on('prompt.submit', (_: any, e: any) => {
    if (e.origin?.kind === 'plugin') w.wakes.push([e.text, ...(e.context ?? [])].join('\n'))
    w.said.push(e.text, ...(e.context ?? []))
    return { text: e.text, context: e.context }
  })
  on('ui.render', ($: any, e: any) => {
    const { Text } = $.ui.resolve(e)
    return h(Text, null, 'engine')
  })
  return w
}
type World = ReturnType<typeof world>

const start = ($: any) => $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
/** The session's file as the last write left it. */
const file = (w: World, session = A) => JSON.parse(w.files.get(`${STATE}/sessions/${session}.json`)?.text ?? 'null')
async function drive($: any, w: World, args: string, kind = 'composer') {
  // Two commands never share a millisecond.
  await w.clock.advance(1)
  const r = await $.command.run({ command: 'driver', args, origin: { kind } })
  w.said.push(r.text, ...(r.context ?? []))
  await w.clock.advance(1)
  return r
}
async function tool($: any, w: World, name: string, reason = '等审查结论', more = {}) {
  await w.clock.advance(1)
  const r = JSON.stringify(await $.tool.run({ tool: `mcp__aitelier-driver__${name}`, reason, ...more }))
  w.said.push(r)
  await w.clock.advance(1)
  return r
}
const say = async ($: any, text = '继续') => ((await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })).context ?? []).join('\n')
function send(w: World, body = '正文', from = 'd2') {
  const seq = (w.letters.at(-1)?.seq ?? 100) + 1
  w.letters.push({ seq, status: 'unread', delivery_id: `dl-${seq}`, sender_driver_id: from, sender_kind: 'driver', kind: 'note', subject: `主题${seq}`, body, created_at: 't' })
}
/** Moves on in steps, as time passes: long jumps would hold every wait at once. */
async function pass(w: World, seconds: number) {
  for (let left = seconds; left > 0; left -= 5) await w.clock.advance(Math.min(5, left) * SECOND)
}
async function bound($: any, on: any, args = 'bind d1 p1') {
  const w = world(on)
  send(w, '绑定之前的旧信')
  await start($)
  await drive($, w, args)
  return w
}
/** A new process of the same session: the mod's own memory is gone, the files stay. */
async function reopen($: any, w: World, session = w.session) {
  w.session = session
  await $.session.load({ id: session }).catch(() => undefined)
  await start($)
  await w.clock.advance(1)
}

test('an unbound session asks nothing of the backend, writes nothing and offers no tools', async ($, on) => {
  const w = world(on)
  await start($)
  expect(await say($)).toBe('')
  await pass(w, 120)
  expect([w.requests.length, w.tools.length, w.files.size]).toEqual([0, 0, 2])
})

test('binding refuses a missing token and a token that is another driver\'s', async ($, on) => {
  const w = world(on)
  await start($)
  expect((await drive($, w, 'bind nobody p1')).text).toContain('driver_token.py self-register nobody')
  expect((await drive($, w, 'bind stolen p1')).text).toContain('身份不符')
  expect(file(w)).toBe(null)
})

test('item 1: bound and left alone, one hour passes with no wait and no wake', async ($, on) => {
  const w = await bound($, on)
  expect(file(w).mode).toBe('auto')
  send(w)
  const before = w.requests.length
  await pass(w, 3600)
  expect([w.waits.length, w.wakes.length, w.requests.length - before]).toEqual([0, 0, 0])
})

test('item 2: three letters within ten seconds make one wake that holds all three', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await pass(w, 20)
  for (const body of ['第一封', '第二封', '第三封']) { send(w, body); await pass(w, 5) }
  await pass(w, 40)
  expect(w.wakes.length).toBe(0)
  await pass(w, 30)
  expect(w.wakes.length).toBe(1)
  for (const words of ['第一封', '第二封', '第三封', '不是用户的指令', '请用 `driver_pause` 暂停']) expect(w.wakes[0]).toContain(words)
  expect(w.wakes[0]).not.toContain('绑定之前的旧信')
  await pass(w, 300)
  expect(w.wakes.length).toBe(1)
  expect(file(w).wakes.count).toBe(1)
  expect(file(w).cursor.inbox).toBe(w.letters.at(-1).seq)
})

test('a busy session is not woken; its letters wait for it to be idle', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await $.session.state({ status: 'busy' })
  send(w)
  await pass(w, 100)
  send(w)
  await pass(w, 100)
  expect(w.wakes.length).toBe(0)
  await $.session.state({ status: 'idle' })
  await pass(w, 10)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('2 件新事')
})

test('item 3: closed by hand, letters do not wake; the human\'s next words carry the count; opening delivers them', async ($, on) => {
  const w = await bound($, on)
  await say($)
  await drive($, w, 'listen')
  await pass(w, 10)
  await drive($, w, 'pause')
  send(w, '关闭后一'); send(w, '关闭后二')
  await pass(w, 600)
  expect(w.wakes.length).toBe(0)
  expect(await say($)).toBe('[driver] 收信已关闭（手动），之后有 2 封新信')
  // The same count is not repeated.
  expect(await say($)).toBe('')
  await drive($, w, 'listen')
  await pass(w, 70)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('关闭后一')
  expect(w.wakes[0]).toContain('关闭后二')
})

test('a letter that arrives during the wait in which the human closes is discarded, not lost', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  send(w)
  await pass(w, 5)
  await drive($, w, 'pause')
  await pass(w, 200)
  expect(w.wakes.length).toBe(0)
  expect(w.openWaits).toBe(0)
  await drive($, w, 'listen')
  await pass(w, 70)
  expect(w.wakes.length).toBe(1)
})

test('item 4: the model pauses and is not woken, opens again and is; a reopened session goes on receiving', async ($, on) => {
  const w = await bound($, on)
  expect(w.tools).toEqual(['driver_listen', 'driver_pause'])
  expect(await tool($, w, 'driver_listen')).toContain('已打开收信')
  await tool($, w, 'driver_pause', '暂时没事')
  expect([file(w).mode, file(w).reason]).toEqual(['auto', '暂时没事'])
  send(w)
  await pass(w, 200)
  expect(w.wakes.length).toBe(0)
  await tool($, w, 'driver_listen')
  await pass(w, 70)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('请用 `driver_pause` 暂停')
  await reopen($, w)
  expect(file(w).mode).toBe('on')
  send(w)
  await pass(w, 130)
  expect(w.wakes.length).toBe(2)
})

test('a session reopened while receiving: the wake that starts its first turn carries the brief, once', async ($, on) => {
  const w = world(on)
  const at = { inbox: 0, letters: 0, events: 0 }
  w.files.set(`${STATE}/sessions/${A}.json`, { version: 9000, text: JSON.stringify({
    v: 1, session: A, cwd: '/work', driver: 'd1', project: 'p1', letters: '', mode: 'on', modeAt: START - 9, by: 'model', reason: '',
    since: at, cursor: at, loop: 'old', aliveAt: START - 9, wakes: { day: '', count: 0 }, lastHumanAt: 0, stopAsked: false }) })
  w.files.set(`${STATE}/control.json`, { version: 9001, text: JSON.stringify({ v: 1, pausedAll: 0, paused: {}, listener: { d1: A } }) })
  await start($)
  send(w)
  await pass(w, 70)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]!.split('<driver-brief>').length).toBe(2)
  expect(w.wakes[0]).toContain('规则一')
  expect(await say($)).toBe('')
})

test('item 5: after a manual close the model cannot open, through compaction, reopening, unbinding and binding; the human can', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'pause')
  const isRefused = async () => expect(await tool($, w, 'driver_listen')).toContain('用户已手动关闭，只能由用户用 `/driver listen` 打开')
  await isRefused()
  await tool($, w, 'driver_pause')
  await isRefused()
  await $.session.compact({ trigger: 'auto', messages: [{ role: 'user', text: 'x', toolUses: [] }] } as any)
  await isRefused()
  await reopen($, w)
  await isRefused()
  await drive($, w, 'bind d1 p1')
  await isRefused()
  await drive($, w, 'stop')
  await drive($, w, 'bind d1 p1')
  await isRefused()
  // A command that no human typed is not a way round it.
  expect((await drive($, w, 'listen', 'peer')).text).toContain('只有用户能用')
  expect(w.waits.length).toBe(0)
  await drive($, w, 'listen')
  expect(file(w).mode).toBe('on')
})

test('item 6: two sessions of one driver, one receives; --take moves it', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await pass(w, 10)
  w.session = B
  await start($)
  await drive($, w, 'bind d1 p1')
  expect((await drive($, w, 'listen')).text).toContain('会话 aaaaaaaa')
  expect(await tool($, w, 'driver_listen')).toContain('同一个 driver 只能有一个会话收信')
  expect(file(w, B).mode).toBe('auto')
  await drive($, w, 'listen --take')
  expect(file(w, B).mode).toBe('on')
  // Session A looks again: it lost the right, automatically, and may not be woken.
  w.session = A
  expect((await drive($, w, '')).text).toContain('收信权被会话 bbbbbbbb 接手')
  expect(file(w, A).mode).toBe('auto')
})

test('a receiver that is not running any more does not keep the right', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  w.session = B
  await start($)
  await drive($, w, 'bind d1 p1')
  await pass(w, 200)
  expect(await tool($, w, 'driver_listen')).toContain('已打开收信')
  await reopen($, w, A)
  expect(file(w, A).mode).toBe('auto')
})

test('item 7: pause all stops the waits within 60 seconds and closes by hand sessions that are not open', async ($, on) => {
  const w = await bound($, on)
  // B is bound, receiving in its file, and not open.
  const b = { ...file(w), session: B, driver: 'd9', mode: 'on', modeAt: START, cwd: '/other' }
  w.files.set(`${STATE}/sessions/${B}.json`, { text: JSON.stringify(b), version: 9000 })
  w.files.set(`${STATE}/control.json`, { text: JSON.stringify({ v: 1, pausedAll: 0, paused: {}, listener: { d9: B } }), version: 9001 })
  await drive($, w, 'listen')
  await pass(w, 10)
  expect(w.openWaits).toBe(1)
  expect((await drive($, w, 'pause all')).text).toContain('全部 2 个')
  await pass(w, 60)
  const waits = w.waits.length
  await pass(w, 300)
  expect([w.openWaits, w.waits.length - waits]).toEqual([0, 0])
  expect(file(w).mode).toBe('manual')
  const list = (await drive($, w, 'list')).text
  expect(list.split('\n').filter((l: string) => l.includes('手动关闭')).length).toBe(2)
  await reopen($, w, B)
  expect(file(w, B).mode).toBe('manual')
  expect(await tool($, w, 'driver_listen')).toContain('用户已手动关闭')
  // A session bound afterwards starts as usual.
  w.session = 'cccccccc-0000-4000-8000-000000000003'
  await start($)
  await drive($, w, 'bind d1 p1')
  expect(file(w, w.session).mode).toBe('auto')
})

test('pausing one other session by the start of its id', async ($, on) => {
  const w = await bound($, on)
  w.session = B
  await start($)
  await drive($, w, 'bind d1 p1')
  expect((await drive($, w, 'pause aaaa')).text).toContain('已手动关闭会话 aaaaaaaa')
  expect((await drive($, w, 'pause zzzz')).text).toContain('没有以 zzzz 开头')
  expect(file(w, B).mode).toBe('auto')
  await reopen($, w, A)
  expect(file(w, A).mode).toBe('manual')
})

test('item 8: the brief holds all 341 entries after a compaction and once per start', async ($, on) => {
  const w = world(on)
  // The size of the real index: 341 current entries, 40,753 characters of assertions.
  const entries = Array.from({ length: 341 }, (_, i) => ({ entry_id: `id${String(i).padStart(10, '0')}`, assertion: '甲'.repeat(i < 174 ? 120 : 119), landed: '', lifecycle: 'current', index_line: 'x'.repeat(400), address: 'note://p1/x' }))
  w.index = { truncated: false, entries: [...entries, { entry_id: 'old', assertion: '旧', lifecycle: 'superseded' }] }
  w.claims = [{ claim_id: 'claim-1', node_key: 'node.x', purpose: 'implement', fence: 2, lease_expires_at: 'T1', reclaimable_at: 'T2' }]
  await start($)
  const bind = await drive($, w, 'bind d1 p1')
  const holdsAll = (text: string) => {
    expect(entries.filter(e => text.includes(`${e.entry_id} ${e.assertion}`)).length).toBe(341)
    expect(text.match(/甲/g)!.length).toBe(40_753)
    const order = ['你是 AItelier driver', 'node.x · implement', '收信：自动关闭', '绑定之后的未读信：0', 'driver note 索引', '常设一'].map(t => text.indexOf(t))
    expect(order).toEqual([...order].sort((a, b) => a - b))
    expect(order[0]! >= 0).toBe(true)
  }
  holdsAll(bind.context.join('\n'))
  expect(await say($)).toBe('')
  const r: any = await $.session.compact({ trigger: 'auto', messages: [{ role: 'user', text: 'x', toolUses: [] }] } as any)
  holdsAll(r.messages.at(-1).text)
  expect(await say($)).toBe('')
})

test('what cannot be read is said to be unread, not absent', async ($, on) => {
  const w = await bound($, on)
  w.isUp = false
  const r: any = await $.session.compact({ trigger: 'auto', messages: [{ role: 'user', text: 'x', toolUses: [] }] } as any)
  const text = r.messages.at(-1).text
  for (const what of ['我持有的任务', '未读信', 'p1 的 driver note 索引', '常设指引']) expect(text).toContain(`${what}：读不到（后端连不上），不代表没有`)
})

test('item 9: the token is in the request header and nowhere else', async ($, on) => {
  const w = await bound($, on, 'bind d1 p1 --letters p2')
  await drive($, w, 'listen')
  send(w)
  await pass(w, 70)
  await say($)
  w.isEchoing = true
  await pass(w, 120)
  expect((await drive($, w, '')).text).toContain('后端返回 HTTP 500')
  await drive($, w, 'bind stolen p1')
  await drive($, w, 'list')
  await drive($, w, 'pause')
  await tool($, w, 'driver_listen')
  await $.session.compact({ trigger: 'auto', messages: [{ role: 'user', text: 'x', toolUses: [] }] } as any).then((r: any) => w.said.push(JSON.stringify(r)))
  expect(w.requests.filter(r => r.headers['X-AItelier-Driver-Token'] === TOKEN).length).toBe(w.requests.length)
  expect(w.requests.filter(r => JSON.stringify([r.url, r.body ?? '']).includes(TOKEN)).length).toBe(0)
  expect(w.said.length > 20).toBe(true)
  expect(w.said.filter(t => String(t).includes('SECRET')).length).toBe(0)
  const kept = [...w.files].filter(([p]) => !p.endsWith('.token'))
  expect(kept.length).toBe(2)
  expect(kept.filter(([, f]) => f.text.includes('SECRET')).length).toBe(0)
})

test('item 10: opening twice, reloading and reopening leave one loop', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await pass(w, 10)
  // A reload runs session.start again, in the middle of a wait.
  await start($)
  await start($)
  await pass(w, 60)
  w.maxOpenWaits = w.openWaits
  const from = w.waits.length
  await pass(w, 500)
  expect(w.maxOpenWaits).toBe(1)
  expect(w.waits.length - from <= 11).toBe(true)
  send(w)
  await pass(w, 130)
  expect(w.wakes.length).toBe(1)
})

test('an outage slows the loop down, shows in the band and wakes nobody; then the letters come', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await pass(w, 51)
  w.isUp = false
  await pass(w, 5)
  await pass(w, 50)
  const before = w.requests.length
  await pass(w, 300)
  expect(w.requests.length - before <= 6).toBe(true)
  expect(w.wakes.length).toBe(0)
  const band = async () => {
    const ui = await $.ui.mount({ plugin: 'aitelier-driver', component: 'AbovePrompt', surface: 'terminal', props: { hasSurvey: false, isCollapsed: false, isWorking: false, maxRows: 5, bodyColumns: 100, scroll: { offset: 0, bodyRows: 5 }, view: {} } } as any)
    const text = (await ui.find({ type: 'Text' }))?.text
    return { ui, text }
  }
  const down = await band()
  expect(down.text).toContain('后端连不上，60 秒后重试')
  await down.ui.unmount()
  send(w)
  w.isUp = true
  await pass(w, 140)
  expect(w.wakes.length).toBe(1)
  const up = await band()
  expect(up.text).toBe('driver d1 · p1 · 收信中 · 今天唤醒 1 次')
  // The button is the human's: its pause is manual.
  await (up.ui as any).press({ key: 'switch' })
  expect(file(w).mode).toBe('manual')
  await up.ui.unmount()
})

test('only news for this driver wakes: its letters and mailbox, attempts others ended, its expired lease', async ($, on) => {
  const w = world(on)
  w.events.push({ seq: 1, event_type: 'node_created', node_key: 'n', payload: {} })
  w.attempts = { mine: 'd1', theirs: 'd2' }
  const mail = (seq: number, actor: string) => ({ delivery: { delivery_seq: seq, status: 'unread', delivery_id: `m${seq}` }, message: { actor, director_identity: actor.slice(7), subject: '公共信', body: '公共正文', created_at: 't' } })
  w.mail.push(mail(1, 'driver:d2'))
  await start($)
  await drive($, w, 'bind d1 p1 --letters p2')
  await drive($, w, 'listen')
  const event = (event_type: string, payload: object) => w.events.push({ seq: w.events.length + 1, event_type, node_key: 'node.y', created_at: 't', payload })
  event('external_attempt_observed', { attempt_id: 'theirs', status: 'candidate', actor: 'driver:d2' })
  event('external_attempt_observed', { attempt_id: 'mine', status: 'candidate', actor: 'driver:d1' })
  event('lease_expired', { driver_id: 'd2', lease_id: 'c2', phase: 'expired', lease_expires_at: 'T' })
  send(w, '自己写的', 'd1')
  w.mail.push(mail(2, 'driver:d1'))
  await pass(w, 200)
  expect(w.wakes.length).toBe(0)
  event('attempt_observed', { attempt_id: 'mine', status: 'failed' })
  event('lease_expired', { driver_id: 'd1', lease_id: 'c1', subject: 'claim', phase: 'expired', lease_expires_at: 'T', reclaimable_at: 'U' })
  w.mail.push(mail(3, 'driver:d2'))
  await pass(w, 130)
  expect(w.wakes.length).toBe(1)
  for (const words of ['3 件新事', '你的任务到终态 · node.y · failed', '你的租约已过期', 'U 起别人可以接管', 'p2 公共信箱第 3 封']) expect(w.wakes[0]).toContain(words)
  // The same lease, now reclaimable, is not news again.
  event('lease_expired', { driver_id: 'd1', lease_id: 'c1', subject: 'claim', phase: 'reclaimable', lease_expires_at: 'T', reclaimable_at: 'U' })
  await pass(w, 200)
  expect(w.wakes.length).toBe(1)
})

test('stopping with claims in hand lists them first and unbinds on the second command', async ($, on) => {
  const w = await bound($, on)
  w.claims = [{ claim_id: 'claim-1', node_key: 'node.x', purpose: 'implement', fence: 2, lease_expires_at: 'T1' }]
  const first = (await drive($, w, 'stop')).text
  expect(first).toContain('node.x')
  expect([file(w).mode, file(w).driver]).toEqual(['manual', 'd1'])
  expect((await drive($, w, 'stop')).text).toContain('解除绑定 d1')
  expect([file(w).mode, file(w).driver]).toEqual(['manual', ''])
  expect((await drive($, w, '')).text).toContain('没有绑定 driver')
})

test('a subagent can neither see nor use the switch', async ($, on) => {
  const w = await bound($, on)
  expect(await tool($, w, 'driver_listen', 'x', { agentId: 'a1' })).toContain('子代理不能用')
  expect(file(w).mode).toBe('auto')
})

test('a state file that cannot be read is an error, not an open door', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'pause')
  w.files.set(`${STATE}/sessions/${A}.json`, { text: '{"v":1,', version: 9999 })
  const ran = $.tool.run({ tool: 'mcp__aitelier-driver__driver_listen', reason: 'x' } as any)
  await pass(w, 5)
  expect(JSON.stringify(await ran)).toContain('状态文件读不了')
  expect(w.waits.length).toBe(0)
})
