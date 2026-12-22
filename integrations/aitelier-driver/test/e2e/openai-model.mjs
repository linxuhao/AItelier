// A scripted stand-in for the OpenAI Responses API, for running the real codex binary in tests:
// codex is pointed at it with -c openai_base_url=http://127.0.0.1:<port>/v1. Every request is
// kept (its turn metadata and body); the test's answer function decides what the "model" says.
import { createServer } from 'node:http'
import { once } from 'node:events'

let n = 0
const sse = events => events.map(e => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`).join('')
const done = item => ({ type: 'response.output_item.done', item })

/** An assistant message. */
export const msg = text => ({ type: 'message', role: 'assistant', id: `m${++n}`, content: [{ type: 'output_text', text }] })

/** A call of a tool the request offers, found by name (in its namespace, for MCP and agent tools). */
export const call = (body, name, args) => {
  for (const t of body.tools ?? []) {
    if (t.type === 'namespace') {
      for (const s of t.tools ?? []) if (s.name === name) return { type: 'function_call', call_id: `call_${++n}`, name, namespace: t.name, arguments: JSON.stringify(args) }
    } else if (t.name === name) return { type: 'function_call', call_id: `call_${++n}`, name, arguments: JSON.stringify(args) }
  }
  throw new Error(`the request offers no tool ${name}: ${(body.tools ?? []).map(t => t.name).join(', ')}`)
}

/** The text of every message in a request's input, with its role. */
export const messages = body =>
  (body.input ?? []).flatMap(it => (it.type === 'message' ? (it.content ?? []).map(c => ({ role: it.role, text: c.text ?? '' })) : []))

/** The first line of the prompt Codex sends to have the conversation summarized (a local compaction). */
export const COMPACTION_PROMPT = 'You are performing a CONTEXT CHECKPOINT COMPACTION.'

/** Whether a request asks for a compaction's summary: its last input item is that prompt. */
export const isCompaction = body => {
  const last = (body.input ?? []).at(-1)
  return last?.type === 'message' && last.role === 'user' && (last.content ?? []).some(c => (c.text ?? '').startsWith(COMPACTION_PROMPT))
}

/**
 * Starts the mock. answer(request) returns the output items of one response, or { items, usage }
 * to report other token usage (a large one makes Codex compact); request is { meta, body, child }
 * where meta is the x-codex-turn-metadata header and child says the request is a subagent's (its
 * thread is not the session's root).
 */
export const startMock = async answer => {
  const requests = []
  const server = createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    if (req.method !== 'POST') {
      res.writeHead(200, { 'content-type': 'application/json' })
      return res.end(JSON.stringify({ models: [], data: [] }))
    }
    let body = {}
    try {
      body = JSON.parse(raw)
    } catch {}
    let meta = {}
    try {
      meta = JSON.parse(req.headers['x-codex-turn-metadata'] ?? '{}')
    } catch {}
    const request = { meta, body, child: Boolean(meta.thread_id && meta.session_id && meta.thread_id !== meta.session_id) }
    requests.push(request)
    let items
    let usage = { input_tokens: 10, input_tokens_details: null, output_tokens: 1, output_tokens_details: null, total_tokens: 11 }
    try {
      const out = answer(request)
      if (out?.items) {
        items = [out.items].flat()
        if (out.usage) usage = out.usage
      } else items = [out].flat()
    } catch (error) {
      items = [msg(`MOCK-ERROR ${error.message}`)]
    }
    request.answer = items
    const id = `r${++n}`
    const payload = sse([{ type: 'response.created', response: { id } }, ...items.map(done), { type: 'response.completed', response: { id, usage } }])
    res.writeHead(200, { 'content-type': 'text/event-stream', 'content-length': Buffer.byteLength(payload) })
    res.end(payload)
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  return { port: server.address().port, requests, close: () => new Promise(r => server.close(r)) }
}
