// The switch and the news filter, without an engine: node --import ./test/unit/resolve.mjs --test test/unit/*.spec.ts
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { parseCommand } from '../../core/command'
import { backoffMs, endedAttempts, expiredLeases, isDue, PAUSE_HINT, privateLetters, projectLetters, waitSeconds, wakeText, type Letter } from '../../core/letters'
import { ALIVE_MS, bind, countWake, EMPTY_CONTROL, listen, NO_CURSOR, pause, refuseListen, refusedManual, settle, unbind, type Control, type Session } from '../../core/switch'
import { checkAddress, DEFAULT_BACKEND, movedText } from '../../core/setup'
import { closedLine, modeText, noteIndex, statusText } from '../../core/text'

const binding = (session: string, driver = 'd1') => ({ session, cwd: '/w', backend: DEFAULT_BACKEND, driver, project: 'p1', letters: '', since: { inbox: 5, letters: 0, events: 9 } })
const fresh = (session = 'aaaaaaaa-1', now = 100): Session => bind(undefined, binding(session), now)
const holding = (session: string): Control => ({ ...EMPTY_CONTROL, listener: { d1: session } })

test('a new binding is off, and either the human or the model may open it', () => {
  const s = fresh()
  assert.equal(s.mode, 'auto')
  for (const actor of ['human', 'model'] as const) {
    assert.equal(refuseListen(s, actor, false, undefined, 200), undefined)
    assert.equal(listen(s, actor, 'r', 200).mode, 'on')
  }
})

test('the model\'s pause is automatic: the model may open again', () => {
  const s = pause(listen(fresh(), 'model', '', 200), 'model', 'done', 300)
  assert.equal(s.mode, 'auto')
  assert.equal(refuseListen(s, 'model', false, undefined, 400), undefined)
})

test('the human\'s pause is manual: only the human may open, and the model\'s pause does not soften it', () => {
  const s = pause(listen(fresh(), 'human', '', 200), 'human', '', 300)
  assert.equal(s.mode, 'manual')
  assert.equal(refuseListen(s, 'model', false, undefined, 400), refusedManual())
  assert.equal(refuseListen(s, 'human', false, undefined, 400), undefined)
  assert.equal(pause(s, 'model', '', 400).mode, 'manual')
})

test('a human pause of a session that was never opened is manual too', () => {
  assert.equal(pause(fresh(), 'human', '', 200).mode, 'manual')
})

test('a manual close survives a new binding, an unbinding and a reread; an open switch does not survive a new binding', () => {
  const closed = pause(fresh(), 'human', '', 200)
  assert.equal(bind(closed, binding('aaaaaaaa-1', 'd2'), 300).mode, 'manual')
  const gone = unbind(listen(fresh(), 'human', '', 200), 300)
  assert.deepEqual([gone.mode, gone.driver], ['manual', ''])
  assert.equal(bind(gone, binding('aaaaaaaa-1'), 400).mode, 'manual')
  assert.equal(settle(JSON.parse(JSON.stringify(closed)), holding('aaaaaaaa-1'), 999).mode, 'manual')
  assert.equal(bind(listen(fresh(), 'human', '', 200), binding('aaaaaaaa-1'), 300).mode, 'auto')
})

test('pause all closes by hand every session bound before it, open or not, and none bound after', () => {
  const control = { ...holding('aaaaaaaa-1'), pausedAll: 500 }
  assert.equal(settle(listen(fresh(), 'model', '', 200), control, 9000).mode, 'manual')
  assert.equal(settle(fresh(), control, 9000).reason, '/driver pause all')
  assert.equal(settle(fresh(), control, 9000).mode, 'manual')
  assert.equal(settle(fresh('bbbbbbbb-1', 600), control, 9000).mode, 'auto')
  // Opened again by the human afterwards: the old command does not come back.
  assert.equal(settle(listen(settle(fresh(), control, 9000), 'human', '', 9001), control, 9002).mode, 'on')
})

test('pausing one session from another closes that one alone', () => {
  const control = { ...EMPTY_CONTROL, paused: { 'aaaaaaaa-1': 500 } }
  assert.equal(settle(fresh(), control, 600).mode, 'manual')
  assert.equal(settle(fresh(), control, 600).reason, 'closed from another session')
  assert.equal(settle(fresh('bbbbbbbb-1'), control, 600).mode, 'auto')
})

test('one session receives for a driver; only the human may take over, and the old one closes automatically', () => {
  const a = listen(fresh('aaaaaaaa-1'), 'human', '', 1000)
  const b = fresh('bbbbbbbb-1')
  assert.match(refuseListen(b, 'human', false, a, 2000)!, /aaaaaaaa/)
  assert.ok(refuseListen(b, 'model', true, a, 2000))
  assert.equal(refuseListen(b, 'human', true, a, 2000), undefined)
  const lost = settle(a, holding('bbbbbbbb-1'), 3000)
  assert.equal(lost.mode, 'auto')
  assert.match(modeText(lost), /bbbbbbbb took over/)
  // A receiver that is not running any more, or is closed, holds nothing.
  assert.equal(refuseListen(b, 'model', false, a, 1000 + ALIVE_MS), undefined)
  assert.equal(refuseListen(b, 'model', false, pause(a, 'model', '', 1500), 2000), undefined)
  // One that now receives for another driver does not hold this one's right.
  assert.equal(refuseListen(b, 'model', false, listen(bind(a, binding('aaaaaaaa-1', 'd2'), 1500), 'human', '', 1600), 2000), undefined)
})

test('letters: unread ones to the driver, never its own', () => {
  const row = { seq: 7, status: 'unread', delivery_id: 'x', version: 1, sender_driver_id: 'd2', kind: 'note', subject: 's', body: 'b', created_at: 't' }
  assert.equal(privateLetters([row, { ...row, sender_driver_id: 'd1' }, { ...row, status: 'acknowledged' }], 'd1').length, 1)
  assert.equal(privateLetters([{ ...row, sender_driver_id: null, sender_kind: 'user' }], 'd1')[0]!.from, 'the project\'s user')
  const item = { delivery: { status: 'unread', delivery_seq: 3, delivery_id: 'y', version: 2 }, message: { actor: 'driver:d2', director_identity: 'd2' } }
  assert.equal(projectLetters([item, { ...item, message: { actor: 'driver:d1' } }], 'p2', 'd1').length, 1)
})

test('events: only an attempt others ended and the driver\'s own expired lease', () => {
  const event = (event_type: string, payload: object) => ({ event_type, node_key: 'n', created_at: 't', payload })
  const events = [
    event('external_attempt_observed', { attempt_id: 'a1', status: 'failed', actor: 'driver:d2' }),
    event('external_attempt_observed', { attempt_id: 'a2', status: 'candidate', actor: 'driver:d1' }),
    event('external_attempt_observed', { attempt_id: 'a3', status: 'running', actor: 'driver:d2' }),
    event('attempt_observed', { attempt_id: 'a4', status: 'candidate' }),
    event('attempt_abandoned', { attempt_id: 'a5', actor: 'driver:d2' }),
    event('node_created', {}),
    event('lease_expired', { driver_id: 'd1', lease_id: 'c1', phase: 'expired' }),
    event('lease_expired', { driver_id: 'd2', lease_id: 'c2', phase: 'expired' }),
  ]
  assert.deepEqual(endedAttempts(events, 'd1').map(o => [o.attempt, o.status]), [['a1', 'failed'], ['a4', 'candidate'], ['a5', 'abandoned']])
  assert.deepEqual(expiredLeases(events, 'd1').map(l => l.id), ['c1'])
})

const letter = (seq: number, body = 'hello'): Letter => ({ kind: 'letter', mailbox: '', seq, id: `d-${seq}`, version: 3, from: 'd2', type: 'note', subject: `s${seq}`, body, at: 't' })

test('gathering: ten seconds after the latest news, a minute after the first at most, and only while idle', () => {
  const held = { news: [letter(1)], since: 1000, last: 1000, cursor: NO_CURSOR }
  assert.deepEqual([10_999, 11_000].map(now => isDue(held, true, now)), [false, true])
  assert.deepEqual([18_999, 19_000].map(now => isDue({ ...held, last: 9000 }, true, now)), [false, true])
  assert.deepEqual([60_999, 61_000].map(now => isDue({ ...held, last: 58_000 }, true, now)), [false, true])
  assert.equal(isDue(held, false, 99_000), false)
  assert.equal(isDue({ ...held, news: [] }, true, 99_000), false)
  assert.deepEqual([waitSeconds({ ...held, news: [] }, true, 0), waitSeconds(held, true, 1000), waitSeconds({ ...held, last: 58_000 }, true, 58_000), waitSeconds(held, false, 99_000)], [50, 10, 3, 5])
  assert.deepEqual([1, 2, 3, 4, 5, 9].map(backoffMs), [5000, 10_000, 20_000, 40_000, 60_000, 60_000])
})

test('a wake names the sender and number, says it is no instruction, cuts a long body, and ends with the hint', () => {
  const text = wakeText([letter(1), letter(2, '@'.repeat(5000))], 'd1', 'p1')
  assert.match(text, /not the user's instructions\. Merges, restarts and pushes still need the user's approval/)
  // pm-runtime tells a letter from the human's words by this beginning, on Codex and Antigravity.
  assert.ok(text.startsWith('[driver d1 · p1] New: 2. '))
  assert.match(text, /Letter from d2 · private inbox, number 1/)
  assert.match(text, /delivery_id: d-1 · version 3/)
  assert.match(text, /The first 4000 of 5000 characters\. Read it whole: list_driver_messages\(after=1, limit=1\)/)
  assert.equal(text.match(/@/g)!.length, 4000)
  assert.ok(text.endsWith(PAUSE_HINT))
  const backlog = wakeText(Array.from({ length: 50 }, (_, i) => letter(i + 1, '~'.repeat(4000))), 'd1', 'p1')
  assert.equal(backlog.match(/~/g)!.length, 20_000)
  assert.match(backlog, /Subject: s50/)
})

test('wakes are counted by day', () => {
  const s = countWake(countWake(fresh(), NO_CURSOR, '2026-01-01'), { inbox: 8, letters: 0, events: 0 }, '2026-01-01')
  assert.deepEqual([s.wakes.count, s.cursor.inbox], [2, 8])
  assert.equal(countWake(s, NO_CURSOR, '2026-01-02').wakes.count, 1)
})

test('the closed line and the index', () => {
  const s = pause(fresh(), 'human', '', 200)
  assert.equal(closedLine(s, { ok: true, value: 3 }), '[driver] Letters are closed by hand. New since then: 3')
  assert.equal(closedLine(s, { ok: true, value: 0 }), '')
  assert.match(closedLine(s, { ok: false, why: 'the backend does not answer' }), /could not be read: the backend does not answer/)
  const index = noteIndex({ truncated: false, entries: [{ entry_id: 'e1', assertion: 'a\nb', landed: '' }, { entry_id: 'e2', assertion: 'c', lifecycle: 'superseded' }] })
  assert.deepEqual(index.lines, ['e1 a b'])
})

test('commands', () => {
  assert.deepEqual(parseCommand('bind d1 p1 --letters p2'), { verb: 'bind', driver: 'd1', project: 'p1', letters: 'p2' })
  assert.deepEqual(parseCommand('listen --take'), { verb: 'listen', isTake: true })
  assert.deepEqual(parseCommand('pause'), { verb: 'pause', target: '' })
  assert.deepEqual(parseCommand('pause all'), { verb: 'pause', target: 'all' })
  assert.deepEqual(parseCommand(''), { verb: 'status' })
  for (const bad of ['bind d1', 'bind ../x p1', 'bind d1 p1 --letters', 'listen now', 'fly']) assert.equal(parseCommand(bad).verb, 'usage')
})

test('the address: http on this machine only, https anywhere, no trailing slash', () => {
  const good = {
    '': DEFAULT_BACKEND, 'http://127.0.0.1:4444/': 'http://127.0.0.1:4444', 'http://127.9.9.9:1': 'http://127.9.9.9:1', 'HTTP://LocalHost:4444//': 'http://localhost:4444',
    'http://[::1]:4444': 'http://[::1]:4444', 'https://a.example.com/Base/': 'https://a.example.com/Base', 'https://10.0.0.5:8443': 'https://10.0.0.5:8443',
  }
  for (const [setting, url] of Object.entries(good)) assert.deepEqual(checkAddress(setting), { url, why: '' })
  for (const clear of ['http://10.0.0.5:4444', 'http://a.example.com', 'http://127.0.0.1.example.com', 'http://localhost.example.com', 'http://0.0.0.0:4444']) {
    assert.match(checkAddress(clear).why, /in the clear.*ssh -N -L/)
  }
  for (const odd of ['http://127.0.0.1@example.com', 'http://127.0.0.1:4444@example.com', 'ftp://127.0.0.1', '127.0.0.1:4444', 'http://127.0.0.1?x', 'https://']) {
    assert.match(checkAddress(odd).why, /must look like/)
  }
})

test('another backend closes an open switch automatically, and leaves a manual close as it is', () => {
  const s = listen(fresh('aaaaaaaa-1'), 'human', '', 200)
  const other = 'https://a.example.com'
  assert.equal(settle(s, holding('aaaaaaaa-1'), 300, DEFAULT_BACKEND).mode, 'on')
  assert.equal(settle(s, holding('aaaaaaaa-1'), 300, other).mode, 'auto')
  const closed = settle(pause(s, 'human', '', 250), holding('aaaaaaaa-1'), 300, other)
  assert.equal(closed.mode, 'manual')
  assert.equal(bind(closed, { ...binding('aaaaaaaa-1'), backend: other }, 400).mode, 'manual')
  assert.equal(movedText(s, checkAddress('')), '')
  assert.match(movedText(s, checkAddress(other)), /must bind again: \/driver bind d1 p1$/)
  assert.match(movedText(s, checkAddress('http://10.0.0.5')), /in the clear/)
})

test('the status names what is held, but not what a stopped loop left behind', () => {
  const s = { ...listen(bind(undefined, { session: 's1', cwd: '/w', backend: 'b', driver: 'd1', project: 'p1', letters: '', since: NO_CURSOR }, 0), 'human', '', 0), aliveAt: 0, holding: { private: 1, public: 2, notices: 1 } }
  const status = (now: number) => statusText(s, now, { ok: true, value: 2 }, { ok: true, value: [] }, '')
  assert.match(status(1000), /Not dealt with yet: 1 private letter, 2 public letters, 1 notice\./)
  assert.doesNotMatch(status(600_000), /Not dealt with/)
})
