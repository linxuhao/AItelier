// A stand-in for the AItelier backend, with the few reads the plugin makes, on a real port.
import { createServer } from 'node:http'

export const TOKEN = 'tok-SECRET-0123456789'

export async function startBackend() {
  const w = { letters: [], events: [], claims: [], waits: 0, openWaits: 0, maxOpenWaits: 0, requests: [], 
    // As long as the note of a real project: a harness that cuts long context off would lose the end.
    notes: Array.from({ length: 341 }, (_, i) => ({ entry_id: `e${i + 1}`, assertion: `rule ${i + 1} ${'words '.repeat(40)}`, landed: '', lifecycle: 'current' })),
  }
  const sleep = ms => new Promise(done => setTimeout(done, ms))
  const after = (rows, seq) => rows.filter(r => r.seq > seq)
  const head = rows => rows.at(-1)?.seq ?? 0
  async function answer(action, b, gone) {
    switch (action) {
      case 'list_driver_messages': {
        if (b.newest) return { messages: w.letters.slice(-1), next_after: head(w.letters), matched_total: w.letters.length }
        const rows = after(w.letters, b.after).filter(l => !b.statuses || b.statuses.includes(l.status))
        return { messages: rows, next_after: head(w.letters), matched_total: rows.length }
      }
      case 'list_director_messages': return { result: { items: [], matched_total: 0, has_more: false, next_after: b.after } }
      case 'list_claims': return { claims: w.claims }
      case 'driver_note_index': return { truncated: false, entries: w.notes }
      case 'driver_postcompact_guidance': return { projection: 'standing one' }
      case 'wait_for_state_change': {
        const until = Date.now() + b.timeout_seconds * 1000
        if (b.timeout_seconds) w.waits++
        for (;;) {
          const inbox = b.include_driver_inbox ? after(w.letters, b.inbox_after).filter(l => l.status === 'unread') : []
          if (inbox.length || gone() || Date.now() >= until) {
            return { events: [], next_after: head(w.events), driver_inbox: inbox, next_inbox_after: Math.max(b.inbox_after ?? 0, head(inbox)), timed_out: !inbox.length }
          }
          await sleep(100)
        }
      }
    }
    throw new Error(`no such query: ${action}`)
  }
  const server = createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    const reply = (status, body) => { res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(body)) }
    const token = req.headers['x-aitelier-driver-token']
    if (req.url === '/api/drivers/me' && !token) return reply(200, { enabled: true, driver_id: null })
    if (token !== TOKEN) return reply(401, {})
    if (req.url === '/api/drivers/me') return reply(200, { enabled: true, driver_id: 'd1' })
    const action = req.url.split('/').at(-1)
    const body = JSON.parse(raw)
    w.requests.push({ at: Date.now(), action, body })
    let isGone = false
    res.on('close', () => { isGone = true })
    const isWait = action === 'wait_for_state_change' && body.timeout_seconds > 0
    if (isWait) w.maxOpenWaits = Math.max(w.maxOpenWaits, ++w.openWaits)
    await answer(action, body, () => isGone).then(a => reply(200, a), e => reply(500, { detail: e.message }))
    if (isWait) w.openWaits--
  })
  server.listen(0, '127.0.0.1')
  await new Promise(done => server.once('listening', done))
  return {
    ...{ url: `http://127.0.0.1:${server.address().port}`, world: w },
    letter(subject) {
      const seq = head(w.letters) + 1
      w.letters.push({ seq, status: 'unread', delivery_id: `del-${seq}`, version: 1, sender_kind: 'driver', sender_driver_id: 'other', kind: 'note', subject, body: `body of ${subject}`, created_at: new Date().toISOString() })
    },
    close() { server.closeAllConnections(); server.close() },
  }
}
