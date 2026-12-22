// The two tools as an MCP server on stdin and stdout.
import { createInterface } from 'node:readline'

import { REASON, TOOLS, type Answer } from '../core/driver'

export type Call = { name: string; input: unknown; meta: Record<string, any> }

export function serve(version: string, onCall: (call: Call) => Promise<Answer>): void {
  const send = (message: object): void => void process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', ...message })}\n`)
  const answer = async (method: string, params: any): Promise<object | undefined> => {
    switch (method) {
      case 'initialize':
        return { protocolVersion: params.protocolVersion ?? '2025-06-18', capabilities: { tools: {} }, serverInfo: { name: 'aitelier-driver', version } }
      case 'ping': return {}
      case 'tools/list':
        return {
          tools: Object.entries(TOOLS).map(([name, description]) => ({
            name, description, inputSchema: REASON, annotations: { readOnlyHint: false, destructiveHint: false, openWorldHint: false },
          })),
        }
      case 'tools/call': {
        const { text, isRefused } = params.name in TOOLS
          ? await onCall({ name: params.name, input: params.arguments, meta: params._meta ?? {} })
          : { text: `there is no tool ${params.name}`, isRefused: true }
        return { content: [{ type: 'text', text }], isError: isRefused }
      }
    }
    return undefined
  }
  createInterface({ input: process.stdin, crlfDelay: Infinity }).on('line', line => {
    let message: any
    try { message = JSON.parse(line) } catch { return }
    if (message?.id === undefined || message.id === null || !message.method) return
    answer(message.method, message.params ?? {}).then(
      result => send(result ? { id: message.id, result } : { id: message.id, error: { code: -32601, message: `method not found: ${message.method}` } }),
      error => send({ id: message.id, error: { code: -32603, message: String(error?.message ?? error) } }),
    )
  }).on('close', () => process.exit(0))
}
