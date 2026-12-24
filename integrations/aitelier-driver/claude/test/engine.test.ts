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
    env: { HOME } as Record<string, string>,
    /** What the backend is like: private to those it knows, with identity off, too old, or a redirect. */
    backend: 'open' as 'open' | 'private' | 'identity-off' | 'old' | 'redirect',
    modelTools: ['Bash', 'mcp__aitelier__state_graph_read', 'mcp__aitelier__state_graph_write'],
    /** The backend answers every request with an error that repeats the token. */
    isEchoing: false,
    /** How many more writes the disk takes. */
    room: Infinity,
    letters: [] as any[],
    mail: [] as any[],
    events: [] as any[],
    attempts: {} as Record<string, string>,
    claims: [] as any[],
    index: { truncated: false, entries: [{ entry_id: 'e1', assertion: 'rule one', landed: '', lifecycle: 'current' }] } as any,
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

  on('env.get', (_: any, e: any) => ({ value: w.env[e.name] }))
  on('tool.list', () => ({ value: w.modelTools.map(name => ({ name, description: '', mcp: name.startsWith('mcp__') })) }))
  on('session.id', () => ({ value: w.session }))
  on('session.cwd', () => ({ value: '/work' }))
  on('fs.exists', (_: any, e: any) => ({ value: [...w.files.keys()].some(p => p === e.path || p.startsWith(`${e.path}/`)) }))
  on('fs.stat', (_: any, e: any) => ({ value: { kind: 'file', size: 1, mtimeMs: 0, isLink: false, version: w.files.get(e.path)!.version } }))
  on('fs.read', (_: any, e: any) => ({ value: w.files.get(e.path)!.text }))
  on('fs.list', (_: any, e: any) => ({
    value: [...w.files.keys()].filter(p => p.startsWith(`${e.path}/`)).map(p => ({ name: p.slice(e.path.length + 1), kind: 'file', size: 1, mtimeMs: 0, isLink: false })),
  }))
  on('fs.write', (_: any, e: any) => {
    if (w.room-- <= 0) throw new Error('no space left')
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
      case 'driver_postcompact_guidance': return { projection: 'standing one' }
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
    const fail = (status: number, detail = '') => ({ value: { status, ok: false, headers: {}, text: JSON.stringify({ detail }) } })
    if (w.backend === 'redirect') return fail(302)
    if (w.backend === 'old') return fail(e.url.endsWith('/me') && e.headers?.['X-AItelier-Driver-Token'] ? 422 : 404, 'Not Found')
    if (w.backend === 'identity-off') return e.url.endsWith('/me') ? { value: { status: 200, ok: true, headers: {}, text: '{"enabled":false,"driver_id":null}' } } : fail(404, 'driver identity is not enabled on this deployment')
    if (!e.headers) return w.backend === 'private' ? fail(403) : { value: { status: 200, ok: true, headers: {}, text: '{"enabled":true,"driver_id":null}' } }
    if (e.headers['X-AItelier-Driver-Token'] !== TOKEN) return { value: { status: 401, ok: false, headers: {}, text: '{}' } }
    const reply = (body: any) => ({ value: { status: 200, ok: true, headers: {}, text: JSON.stringify(body) } })
    if (e.url.endsWith('/api/drivers/me')) return reply({ enabled: true, driver_id: 'd1' })
    const action = e.url.split('/').at(-1)
    const b = JSON.parse(e.body)
    if (b.project_id === 'gone') return fail(404, "state project 'gone' not found")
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
  on('session.end', (_: any, e: any) => ({ sessionId: e.sessionId }))
  on('session.state', (_: any, e: any) => ({ status: e.status }))
  on('turn.start', (_: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_: any, e: any) => ({ text: e.answer }))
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
async function tool($: any, w: World, name: string, reason = 'waiting for the review', more = {}) {
  await w.clock.advance(1)
  const r = JSON.stringify(await $.tool.run({ tool: `mcp__aitelier-driver__${name}`, reason, ...more }))
  w.said.push(r)
  await w.clock.advance(1)
  return r
}
const say = async ($: any, text = 'go on') => ((await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })).context ?? []).join('\n')
function send(w: World, body = 'body', from = 'd2') {
  const seq = (w.letters.at(-1)?.seq ?? 100) + 1
  w.letters.push({ seq, status: 'unread', delivery_id: `dl-${seq}`, version: 1, sender_driver_id: from, sender_kind: 'driver', kind: 'note', subject: `subject ${seq}`, body, created_at: 't' })
}
function post(w: World, project = 'public') {
  const seq = (w.mail.at(-1)?.delivery.delivery_seq ?? 0) + 1
  w.mail.push({ delivery: { delivery_seq: seq, status: 'unread', delivery_id: `m${seq}`, version: 1 }, message: { actor: 'driver:d2', director_identity: 'd2', subject: `${project} ${seq}`, body: 'b', created_at: 't' } })
}
const turnStarts = ($: any, turnId: string, agentId?: string) => $.turn.start({ text: 't', turnId, ...(agentId ? { agentId } : {}) })
const turnEnds = ($: any, turnId: string, agentId?: string) => $.turn.complete({ answer: 'a', durationMs: 1, isAborted: false, reason: 'answer', turnId, ...(agentId ? { agentId } : {}) })
/** Moves on in steps, as time passes: long jumps would hold every wait at once. */
async function pass(w: World, seconds: number) {
  for (let left = seconds; left > 0; left -= 5) await w.clock.advance(Math.min(5, left) * SECOND)
}
/** What the band above the prompt says. */
async function band($: any) {
  const ui = await $.ui.mount({ plugin: 'aitelier-driver', component: 'AbovePrompt', surface: 'terminal', props: { hasSurvey: false, isCollapsed: false, isWorking: false, maxRows: 5, bodyColumns: 100, scroll: { offset: 0, bodyRows: 5 }, view: {} } } as any)
  const text = (await ui.find({ type: 'Text' }))?.text
  return { ui, text }
}
async function bound($: any, on: any, args = 'bind d1 p1') {
  const w = world(on)
  send(w, 'an old letter from before')
  await start($)
  await drive($, w, args)
  return w
}
/**
 * The same process comes back to a session, or goes to another one. The test engine lets no test
 * answer session.load, whose hook does what the start's does, so a start stands for it.
 */
async function reopen($: any, w: World, session = w.session) {
  await $.session.end({ reason: 'resume', sessionId: w.session, resume: { id: w.session } })
  w.session = session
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
  expect((await drive($, w, 'bind stolen p1')).text).toContain('this token belongs to d1, not to stolen')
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
  for (const body of ['first body', 'second body', 'third body']) { send(w, body); await pass(w, 5) }
  expect(w.wakes.length).toBe(0)
  await pass(w, 10)
  expect(w.wakes.length).toBe(1)
  for (const words of ['first body', 'second body', 'third body', 'not the user\'s instructions', 'pause them with `driver_pause`']) expect(w.wakes[0]).toContain(words)
  expect(w.wakes[0]).not.toContain('an old letter from before')
  await pass(w, 300)
  expect(w.wakes.length).toBe(1)
  expect(file(w).wakes.count).toBe(1)
  expect(file(w).cursor.inbox).toBe(w.letters.at(-1).seq)
})

test('letters that keep coming hold a wake back for a minute at most', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await pass(w, 20)
  for (let i = 0; i < 11; i++) { send(w); await pass(w, 5) }
  expect(w.wakes.length).toBe(0)
  for (let i = 0; i < 3; i++) { send(w); await pass(w, 5) }
  expect(w.wakes.length).toBe(1)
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
  expect((await drive($, w, '')).text).toContain('Not dealt with yet: 2 private letters. They wake this session when its turn ends')
  const busy = await band($)
  expect(busy.text).toContain('receiving, not dealt with yet: 2 private letters')
  await busy.ui.unmount()
  await $.session.state({ status: 'idle' })
  await pass(w, 10)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('New: 2.')
  expect((await drive($, w, '')).text).not.toContain('Not dealt with yet')
  const idle = await band($)
  expect(idle.text).toContain('receiving')
  expect(idle.text).not.toContain('not dealt with yet')
  await idle.ui.unmount()
})

// The events as they came in 2.1.355, in the terminal and with an SDK host: while a background agent or a workflow
// runs, the end of the turn raises no `idle`. That comes once the last of them has ended.
test('a finished turn counts as idle while background agents run; a running one is not interrupted', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await $.session.state({ status: 'busy' })
  await turnStarts($, 't1')
  await turnStarts($, 'a1', 'agent-1')
  for (let i = 0; i < 3; i++) { send(w); await pass(w, 5) }
  // Another agent's end is not the end of the turn.
  await turnStarts($, 'a2', 'agent-2')
  await turnEnds($, 'a2', 'agent-2')
  await pass(w, 100)
  expect(w.wakes.length).toBe(0)
  await turnEnds($, 't1')
  await pass(w, 10)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('New: 3.')
  // The wake is a turn of its own, and the agent still runs.
  await turnStarts($, 't2')
  send(w)
  await pass(w, 100)
  expect(w.wakes.length).toBe(1)
  await turnEnds($, 't2')
  await pass(w, 10)
  expect(w.wakes.length).toBe(2)
  // A question of the agent's stands before the human: no wake over it.
  await $.session.state({ status: 'waiting', waitingFor: 'permission prompt' })
  send(w)
  await pass(w, 100)
  expect(w.wakes.length).toBe(2)
  await $.session.state({ status: 'busy' })
  await pass(w, 10)
  expect(w.wakes.length).toBe(3)
  expect(file(w).cursor.inbox).toBe(w.letters.at(-1).seq)
})

test('the band counts what is not dealt with yet, private and public apart, and follows the session\'s own acknowledgements', async ($, on) => {
  const w = await bound($, on, 'bind d1 p1 --letters p2')
  await drive($, w, 'listen')
  await $.session.state({ status: 'busy' })
  await turnStarts($, 't1')
  // More than the backend gives on one page.
  for (let i = 0; i < 130; i++) send(w)
  post(w); post(w)
  const line = async () => { const { ui, text } = await band($); await ui.unmount(); return text }
  await pass(w, 60)
  expect(await line()).toContain('receiving, not dealt with yet: 130 private letters, 2 public letters · ')
  for (const l of w.letters.slice(-128)) l.status = 'acknowledged'
  // A letter to everyone stays unread until all have acknowledged it.
  w.mail[0].acked_by_me = true
  await pass(w, 40)
  expect(await line()).toContain('receiving, not dealt with yet: 2 private letters, 1 public letter · ')
  expect((await drive($, w, '')).text).toContain('Not dealt with yet: 2 private letters, 1 public letter. They wake this session when its turn ends')
  for (const l of w.letters) l.status = 'acknowledged'
  await pass(w, 40)
  expect(await line()).toContain('receiving, not dealt with yet: 1 public letter · ')
  w.mail[1].delivery.status = 'resolved'
  await pass(w, 40)
  expect(await line()).toBe('driver d1 · p1 · receiving · wakes today: 0')
  // Asked now and then, not at every look.
  send(w)
  await pass(w, 10)
  const asked = () => w.requests.filter(r => r.url.endsWith('list_driver_messages')).length
  const before = asked()
  await pass(w, 300)
  expect(asked() - before >= 5 && asked() - before <= 10).toBe(true)
  await turnEnds($, 't1')
  await pass(w, 10)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('New: 1.')
})

test('what a paused loop held is not shown any more once the letters are opened again', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await $.session.state({ status: 'busy' })
  send(w)
  await pass(w, 20)
  await drive($, w, 'pause')
  await pass(w, 10)
  w.letters.at(-1).status = 'acknowledged'
  await $.session.state({ status: 'idle' })
  await drive($, w, 'listen')
  await pass(w, 5)
  const { ui, text } = await band($)
  expect(text).toContain('receiving')
  expect(text).not.toContain('not dealt with yet')
  await ui.unmount()
})

test('letters that a busy session dealt with by itself do not wake it afterwards', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await $.session.state({ status: 'busy' })
  send(w, 'body A')
  await pass(w, 100)
  w.letters.at(-1).status = 'acknowledged'
  await $.session.state({ status: 'idle' })
  await pass(w, 100)
  expect(w.wakes.length).toBe(0)
  expect(file(w).cursor.inbox).toBe(w.letters.at(-1).seq)
  await $.session.state({ status: 'busy' })
  send(w, 'body B')
  send(w, 'still open')
  await pass(w, 100)
  w.letters.at(-2).status = 'acknowledged'
  await $.session.state({ status: 'idle' })
  await pass(w, 10)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('New: 1.')
  expect(w.wakes[0]).toContain('still open')
  expect(w.wakes[0]).not.toContain('body B')
})

test('so is a letter of the project mailbox that was dealt with meanwhile', async ($, on) => {
  const w = await bound($, on, 'bind d1 p1 --letters p2')
  await drive($, w, 'listen')
  await $.session.state({ status: 'busy' })
  for (const seq of [1, 2]) w.mail.push({ delivery: { delivery_seq: seq, status: 'unread', delivery_id: `m${seq}`, version: 1 }, message: { actor: 'driver:d2', director_identity: 'd2', subject: `public ${seq}`, body: 'b', created_at: 't' } })
  await pass(w, 100)
  w.mail[0].delivery.status = 'acknowledged'
  await $.session.state({ status: 'idle' })
  await pass(w, 10)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('New: 1.')
  expect(w.wakes[0]).toContain('public 2')
})

test('item 3: closed by hand, letters do not wake; the human\'s next words carry the count; opening delivers them', async ($, on) => {
  const w = await bound($, on)
  await say($)
  await drive($, w, 'listen')
  await pass(w, 10)
  await drive($, w, 'pause')
  send(w, 'closed one'); send(w, 'closed two')
  await pass(w, 600)
  expect(w.wakes.length).toBe(0)
  expect(await say($)).toBe('[driver] Letters are closed by hand. New since then: 2')
  // The same count is not repeated.
  expect(await say($)).toBe('')
  await drive($, w, 'listen')
  await pass(w, 70)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('closed one')
  expect(w.wakes[0]).toContain('closed two')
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
  expect(await tool($, w, 'driver_listen')).toContain('Receiving for d1')
  await tool($, w, 'driver_pause', 'nothing for now')
  expect([file(w).mode, file(w).reason]).toEqual(['auto', 'nothing for now'])
  send(w)
  await pass(w, 200)
  expect(w.wakes.length).toBe(0)
  await tool($, w, 'driver_listen')
  await pass(w, 70)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]).toContain('pause them with `driver_pause`')
  await reopen($, w)
  expect(file(w).mode).toBe('on')
  send(w)
  await pass(w, 130)
  expect(w.wakes.length).toBe(2)
})

test('a session reopened while receiving: the wake that starts its first turn carries the brief, once', async ($, on) => {
  const w = world(on)
  receiving(w)
  await start($)
  send(w)
  await pass(w, 70)
  expect(w.wakes.length).toBe(1)
  expect(w.wakes[0]!.split('<driver-brief>').length).toBe(2)
  expect(w.wakes[0]).toContain('rule one')
  expect(w.wakes[0]).toContain('State keeps the work')
  expect(await say($)).toBe('')
})

test('item 5: after a manual close the model cannot open, through compaction, reopening, unbinding and binding; the human can', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'pause')
  const isRefused = async () => expect(await tool($, w, 'driver_listen')).toContain('Only the human can open them again, with `/driver listen`')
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
  expect((await drive($, w, 'listen', 'peer')).text).toContain('Only the human can use this command')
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
  expect((await drive($, w, 'listen')).text).toContain('Session aaaaaaaa')
  expect(await tool($, w, 'driver_listen')).toContain('only one session may receive for a driver')
  expect(file(w, B).mode).toBe('auto')
  await drive($, w, 'listen --take')
  expect(file(w, B).mode).toBe('on')
  // Session A looks again: it lost the right, automatically, and may not be woken.
  w.session = A
  expect((await drive($, w, '')).text).toContain('session bbbbbbbb took over')
  expect(file(w, A).mode).toBe('auto')
})

test('a receiver that is not running any more does not keep the right', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  w.session = B
  await start($)
  await drive($, w, 'bind d1 p1')
  await pass(w, 200)
  expect(await tool($, w, 'driver_listen')).toContain('Receiving for d1')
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
  expect((await drive($, w, 'pause all')).text).toContain('every bound session (2)')
  await pass(w, 60)
  const waits = w.waits.length
  await pass(w, 300)
  expect([w.openWaits, w.waits.length - waits]).toEqual([0, 0])
  expect(file(w).mode).toBe('manual')
  const list = (await drive($, w, 'list')).text
  expect(list.split('\n').filter((l: string) => l.includes('closed by hand')).length).toBe(2)
  await reopen($, w, B)
  expect(file(w, B).mode).toBe('manual')
  expect(await tool($, w, 'driver_listen')).toContain('The human closed the letters by hand')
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
  expect((await drive($, w, 'pause aaaa')).text).toContain('Closed by hand: session aaaaaaaa')
  expect((await drive($, w, 'pause zzzz')).text).toContain('No bound session starts with zzzz')
  expect(file(w, B).mode).toBe('auto')
  await reopen($, w, A)
  expect(file(w, A).mode).toBe('manual')
})

test('item 8: the brief holds all 341 entries after a compaction and once per start', async ($, on) => {
  const w = world(on)
  // The size of the real index: 341 current entries, 40,753 characters of assertions.
  const entries = Array.from({ length: 341 }, (_, i) => ({ entry_id: `id${String(i).padStart(10, '0')}`, assertion: '@'.repeat(i < 174 ? 120 : 119), landed: '', lifecycle: 'current', index_line: 'x'.repeat(400), address: 'note://p1/x' }))
  w.index = { truncated: false, entries: [...entries, { entry_id: 'old', assertion: 'old', lifecycle: 'superseded' }] }
  w.claims = [{ claim_id: 'claim-1', node_key: 'node.x', purpose: 'implement', fence: 2, lease_expires_at: 'T1', reclaimable_at: 'T2' }]
  await start($)
  const bind = await drive($, w, 'bind d1 p1')
  const holdsAll = (text: string) => {
    expect(entries.filter(e => text.includes(`${e.entry_id} ${e.assertion}`)).length).toBe(341)
    expect(text.match(/@/g)!.length).toBe(40_753)
    const order = ['You are the AItelier driver', 'node.x · implement', 'Letters: off', 'Unread since the binding: 0', 'Driver note index', 'standing one'].map(t => text.indexOf(t))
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
  for (const what of ['Tasks I hold', 'Unread letters', 'Driver note index of p1', 'Standing guidance']) expect(text).toContain(`${what}: could not be read (the backend does not answer); this does not mean there are none`)
})

test('item 9: the token is in the request header and nowhere else', async ($, on) => {
  const w = await bound($, on, 'bind d1 p1 --letters p2')
  await drive($, w, 'listen')
  send(w)
  await pass(w, 70)
  await say($)
  w.isEchoing = true
  await pass(w, 120)
  expect((await drive($, w, '')).text).toContain('the backend answered HTTP 500')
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
  // Each in the middle of a wait.
  await start($)
  await start($)
  await reopen($, w)
  await drive($, w, 'listen')
  await drive($, w, 'pause')
  await drive($, w, 'listen')
  await pass(w, 20)
  await drive($, w, 'bind d1 p1')
  await drive($, w, 'listen')
  await pass(w, 60)
  const from = w.waits.length
  await pass(w, 500)
  expect(w.maxOpenWaits).toBe(1)
  expect(w.waits.length - from <= 11).toBe(true)
  send(w)
  await pass(w, 130)
  expect(w.wakes.length).toBe(1)
})

/** The files of a session that receives, as a copy of the module that is gone left them. */
function receiving(w: World) {
  const at = { inbox: 0, letters: 0, events: 0 }
  w.files.set(`${STATE}/sessions/${A}.json`, { version: 9000, text: JSON.stringify({
    v: 1, session: A, cwd: '/work', driver: 'd1', project: 'p1', backend: 'http://127.0.0.1:4444', letters: '', mode: 'on', modeAt: START - 9, by: 'model', reason: '',
    since: at, cursor: at, loop: 'old', aliveAt: START - 9, wakes: { day: '', count: 0 }, lastHumanAt: 0, stopAsked: false }) })
  w.files.set(`${STATE}/control.json`, { version: 9001, text: JSON.stringify({ v: 1, pausedAll: 0, paused: {}, listener: { d1: A } }) })
}

test('leaving a session that receives and coming back within its wait leaves it one loop', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'listen')
  await pass(w, 10)
  await reopen($, w, B)
  await drive($, w, 'bind d1 p1')
  await drive($, w, 'listen --take')
  await pass(w, 10)
  await reopen($, w, A)
  await drive($, w, 'listen --take')
  await pass(w, 10)
  // The first wait of A and the one of B, which the engine does not cut off.
  expect([w.openWaits, w.maxOpenWaits]).toEqual([2, 2])
  await pass(w, 60)
  w.maxOpenWaits = w.openWaits
  send(w)
  await pass(w, 200)
  expect([w.maxOpenWaits, w.wakes.length]).toEqual([1, 1])
  expect(file(w, A).mode).toBe('on')
})

test('after a reload the new loop takes the place of the one the old copy left in the file', async ($, on) => {
  const w = world(on)
  receiving(w)
  await start($)
  await pass(w, 5)
  expect([file(w).loop === 'old', w.waits.length]).toEqual([false, 1])
  // And one that finds a newer name there ends, and leaves it.
  w.files.set(`${STATE}/sessions/${A}.json`, { version: ++w.versions + 10_000, text: JSON.stringify({ ...file(w), loop: 'newer' }) })
  await pass(w, 200)
  expect([file(w).loop, w.waits.length]).toEqual(['newer', 1])
})

test('a disk that fails while the switch opens does not leave it on with nothing behind it', async ($, on) => {
  const w = await bound($, on)
  // The receiving right and the switch are written; the loop's own first write is not.
  w.room = 2
  await drive($, w, 'listen').catch(() => undefined)
  expect(file(w).mode).toBe('on')
  await pass(w, 10)
  w.room = Infinity
  send(w)
  await pass(w, 130)
  expect(w.wakes.length).toBe(1)
})

test('coming back to a session in the same process, its next words carry the brief again; a reload brings none', async ($, on) => {
  const w = await bound($, on)
  expect(await say($)).toBe('')
  await start($)
  expect(await say($)).toBe('')
  await reopen($, w)
  expect(await say($)).toContain('rule one')
  expect(await say($)).toBe('')
  await $.session.end({ reason: 'clear', sessionId: A, resume: { id: A } })
  expect(await say($)).toContain('rule one')
})

test('each session of one process is offered the tools', async ($, on) => {
  const w = await bound($, on)
  expect(w.tools).toEqual(['driver_listen', 'driver_pause'])
  // A /clear raises no session.start for the session that follows.
  w.session = B
  await drive($, w, 'bind d1 p1')
  expect(w.tools.length).toBe(4)
  await reopen($, w, A)
  expect(w.tools.length).toBe(6)
})

test('the driver\'s own unread letters are not counted: they wake nobody', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'pause')
  send(w, 'to myself', 'd1')
  expect(await say($)).toBe('')
  send(w)
  expect(await say($)).toContain('New since then: 1')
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
  const down = await band($)
  expect(down.text).toContain('the backend does not answer; next try in 60 s')
  await down.ui.unmount()
  send(w)
  w.isUp = true
  await pass(w, 140)
  expect(w.wakes.length).toBe(1)
  const up = await band($)
  expect(up.text).toBe('driver d1 · p1 · receiving · wakes today: 1')
  // The button is the human's: its pause is manual.
  await (up.ui as any).press({ key: 'switch' })
  expect(file(w).mode).toBe('manual')
  await up.ui.unmount()
})

test('only news for this driver wakes: its letters and mailbox, attempts others ended, its expired lease', async ($, on) => {
  const w = world(on)
  w.events.push({ seq: 1, event_type: 'node_created', node_key: 'n', payload: {} })
  w.attempts = { mine: 'd1', theirs: 'd2' }
  const mail = (seq: number, actor: string) => ({ delivery: { delivery_seq: seq, status: 'unread', delivery_id: `m${seq}`, version: 1 }, message: { actor, director_identity: actor.slice(7), subject: 'public', body: 'public body', created_at: 't' } })
  w.mail.push(mail(1, 'driver:d2'))
  await start($)
  await drive($, w, 'bind d1 p1 --letters p2')
  await drive($, w, 'listen')
  const event = (event_type: string, payload: object) => w.events.push({ seq: w.events.length + 1, event_type, node_key: 'node.y', created_at: 't', payload })
  event('external_attempt_observed', { attempt_id: 'theirs', status: 'candidate', actor: 'driver:d2' })
  event('external_attempt_observed', { attempt_id: 'mine', status: 'candidate', actor: 'driver:d1' })
  event('lease_expired', { driver_id: 'd2', lease_id: 'c2', phase: 'expired', lease_expires_at: 'T' })
  send(w, 'its own', 'd1')
  w.mail.push(mail(2, 'driver:d1'))
  await pass(w, 200)
  expect(w.wakes.length).toBe(0)
  event('attempt_observed', { attempt_id: 'mine', status: 'failed' })
  event('lease_expired', { driver_id: 'd1', lease_id: 'c1', subject: 'claim', phase: 'expired', lease_expires_at: 'T', reclaimable_at: 'U' })
  w.mail.push(mail(3, 'driver:d2'))
  await pass(w, 130)
  expect(w.wakes.length).toBe(1)
  for (const words of ['New: 3.', 'Your attempt ended · node.y · failed', 'Your lease expired', 'others can take it over from U', 'mailbox of project p2, number 3']) expect(w.wakes[0]).toContain(words)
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
  expect((await drive($, w, 'stop')).text).toContain('no longer bound to d1')
  expect([file(w).mode, file(w).driver]).toEqual(['manual', ''])
  expect((await drive($, w, '')).text).toContain('not bound to an AItelier driver')
})

test('a subagent can neither see nor use the switch', async ($, on) => {
  const w = await bound($, on)
  expect(await tool($, w, 'driver_listen', 'x', { agentId: 'a1' })).toContain('a subagent cannot use it')
  expect(file(w).mode).toBe('auto')
})

test('a state file that cannot be read is an error, not an open door', async ($, on) => {
  const w = await bound($, on)
  await drive($, w, 'pause')
  w.files.set(`${STATE}/sessions/${A}.json`, { text: '{"v":1,', version: 9999 })
  const ran = $.tool.run({ tool: 'mcp__aitelier-driver__driver_listen', reason: 'x' } as any)
  await pass(w, 5)
  expect(JSON.stringify(await ran)).toContain('the state file cannot be read')
  expect(w.waits.length).toBe(0)
})

test('the address: a token never leaves for plain http elsewhere; a trailing slash is dropped', { options: { backend_url: 'http://aitelier.example.com:4444' } }, async ($, on) => {
  const w = world(on)
  await start($)
  for (const args of ['', 'bind d1 p1']) {
    const { text } = await drive($, w, args)
    expect(text).toContain('would cross the network in the clear')
    expect(text).toContain('ssh -N -L 4444:127.0.0.1:4444')
  }
  expect([w.requests.length, file(w)]).toEqual([0, null])
})

test('an https address is used as it is set, and no redirect is followed with the token', { options: { backend_url: 'https://aitelier.example.com/x/' } }, async ($, on) => {
  const w = await bound($, on)
  expect(file(w).backend).toBe('https://aitelier.example.com/x')
  expect(w.requests.filter(r => r.url.startsWith('https://aitelier.example.com/x/api/') && r.redirect === 'manual').length).toBe(w.requests.length)
  w.backend = 'redirect'
  expect((await drive($, w, 'bind d1 p1')).text).toContain('answers with a redirect')
})

for (const mode of ['on', 'manual'] as const) {
  test(`a session bound at another backend neither waits nor delivers until it is bound again (${mode})`, async ($, on) => {
    const w = world(on)
    const at = { inbox: 0, letters: 0, events: 0 }
    w.files.set(`${STATE}/sessions/${A}.json`, { version: 9000, text: JSON.stringify({
      v: 1, session: A, cwd: '/work', driver: 'd1', project: 'p1', backend: 'http://127.0.0.1:5555', letters: '', mode, modeAt: START - 9, by: 'human', reason: '',
      since: at, cursor: at, loop: 'old', aliveAt: START - 9, wakes: { day: '', count: 0 }, lastHumanAt: 0, stopAsked: false }) })
    w.files.set(`${STATE}/control.json`, { version: 9001, text: JSON.stringify({ v: 1, pausedAll: 0, paused: {}, listener: { d1: A } }) })
    send(w)
    await start($)
    await pass(w, 200)
    const words = 'bound at http://127.0.0.1:5555, and backend_url now says http://127.0.0.1:4444'
    expect(await say($)).toContain(words)
    // Said once, not on every prompt.
    expect(await say($)).toBe('')
    expect((await drive($, w, '')).text).toContain(words)
    expect((await drive($, w, 'listen')).text).toContain('must bind again: /driver bind d1 p1')
    expect(await tool($, w, 'driver_listen')).toContain('must bind again')
    await $.session.compact({ trigger: 'auto', messages: [{ role: 'user', text: 'x', toolUses: [] }] } as any)
    expect([w.requests.length, w.wakes.length]).toEqual([0, 0])
    await drive($, w, 'bind d1 p1')
    expect([file(w).mode, file(w).backend]).toEqual([mode === 'manual' ? 'manual' : 'auto', 'http://127.0.0.1:4444'])
    await drive($, w, 'listen')
    send(w)
    await pass(w, 70)
    expect(w.wakes.length).toBe(1)
  })
}

test('/driver in an unbound session names the first thing missing and its fix, step by step', async ($, on) => {
  const w = world(on)
  const tokens = [...w.files]
  w.files.clear()
  w.modelTools = ['Bash']
  await start($)
  const guide = async () => (await drive($, w, '')).text.split('\n\n/driver  ')[0]!
  const expectOnly = (text: string, has: string[], lacks: string[]) => {
    for (const words of has) expect(text).toContain(words)
    for (const words of lacks) expect(text).not.toContain(words)
  }
  w.isUp = false
  expectOnly(await guide(), ['1. MISSING', 'does not answer', 'docker compose up -d', 'ssh -N -L'], ['2. ', '/driver bind'])
  w.isUp = true
  w.backend = 'old'
  expectOnly(await guide(), ['1. MISSING', 'may be older than this plugin needs'], ['2. ', '/driver bind'])
  w.backend = 'identity-off'
  expectOnly(await guide(), ['1. ok', '2. MISSING', 'AITELIER_DRIVER_IDENTITY=on', 'AITELIER_DRIVER_TOKEN_PEPPER'], ['3. MISSING', '3. ok', '/driver bind'])
  w.backend = 'private'
  expectOnly(await guide(), ['2. not known yet', '3. MISSING', 'driver_token.py self-register <driver>'], ['4. ', '/driver bind'])
  w.backend = 'open'
  expectOnly(await guide(), ['2. ok', '3. MISSING'], ['4. ', '/driver bind'])
  for (const [path, f] of tokens) w.files.set(path, f)
  expectOnly(await guide(), ['3. ok: a token on this machine for: d1, stolen', '4. MISSING', 'claude mcp add-json', '~/.aitelier-drivers/<driver>.token', 'Binding already works: /driver bind <driver> <project>'], ['SECRET'])
  w.files.delete(`${HOME}/.aitelier-drivers/stolen.token`)
  w.modelTools.push('mcp__any__state_graph_read', 'mcp__any__state_graph_write')
  expectOnly(await guide(), ['4. ok', 'Bind this session: /driver bind d1 <project>'], ['MISSING'])
  // The guide asks without a token, and leaves nothing behind.
  expect(w.requests.filter(r => r.headers).length).toBe(0)
  expect(file(w)).toBe(null)
})

test('bind says the same for each failure, and binds nothing', async ($, on) => {
  const w = world(on)
  w.files.set(`${HOME}/.aitelier-drivers/stale.token`, { text: 'replaced', version: 1 })
  await start($)
  const why = async (args = 'bind d1 p1') => (await drive($, w, args)).text
  w.isUp = false
  expect(await why()).toContain('docker compose up -d')
  w.isUp = true
  w.backend = 'identity-off'
  expect(await why()).toContain('AITELIER_DRIVER_IDENTITY=on')
  w.backend = 'old'
  expect(await why()).toContain('(HTTP 422); it may be older than this plugin needs')
  w.backend = 'open'
  expect(await why('bind stale p1')).toContain('self-register stale --rotate')
  expect(await why('bind d1 gone')).toContain('the backend has no such project')
  expect(file(w)).toBe(null)
})

test('without HOME the user\'s profile folder is home; without either, that is said', async ($, on) => {
  const w = world(on)
  w.env = { USERPROFILE: HOME }
  await start($)
  await drive($, w, 'bind d1 p1')
  expect(file(w).driver).toBe('d1')
  w.env = {}
  expect((await drive($, w, '')).text).toContain('neither HOME nor USERPROFILE is set')
})
