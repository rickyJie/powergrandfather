import { appendFileSync, readFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'

// Loaded only by CSM's explicit -e argument. Never installs global hooks.
export default function observer(pi) {
  const target = process.env.CSM_PI_EVENTS_FILE
  const managed = process.env.CSM_PI_SESSION_ID
  if (!target || !managed) return
  let turn = null
  let tool = null
  const tools = new Map()
  let startTicks
  try { startTicks = readFileSync(`/proc/${process.pid}/stat`, 'utf8').split(')').at(-1).trim().split(/\s+/)[19] }
  catch { return }
  function record(event, ctx, status, extra = {}) {
    try {
      appendFileSync(target, JSON.stringify({
        event, managed, pid: process.pid, start_ticks: startTicks,
        native: ctx.sessionManager.getSessionId(), session_file: ctx.sessionManager.getSessionFile(), cwd: ctx.cwd,
        ts: new Date().toISOString(), status, tool, turn_id: turn, ...extra,
      }) + '\n', { mode: 0o600 })
    } catch { /* Observer failures must not interrupt Pi. */ }
  }
  pi.on('session_start', (_event, ctx) => {
    turn = null; tool = null; tools.clear()
    record('session_start', ctx, ctx.isIdle() ? 'idle' : 'running')
  })
  pi.on('agent_start', (_event, ctx) => {
    turn = randomUUID(); tool = null; tools.clear()
    record('agent_start', ctx, 'running')
  })
  pi.on('tool_execution_start', (event, ctx) => {
    tool = event.toolName
    tools.set(event.toolCallId, tool)
    record('tool', ctx, 'running')
  })
  pi.on('tool_execution_end', (event, ctx) => {
    tools.delete(event.toolCallId)
    tool = [...tools.values()].at(-1) ?? null
    record('tool', ctx, 'running')
  })
  pi.on('agent_end', (event, ctx) => {
    tool = null; tools.clear()
    const message = event.messages.filter(m => m.role === 'assistant').at(-1)
    const aborted = !message || ['aborted', 'error'].includes(message.stopReason)
    const text = (message?.content ?? []).filter(c => c.type === 'text').map(c => c.text).join('\n')
    record('agent_end', ctx, 'idle', { aborted, assistant_text: text.slice(0, 16000) })
  })
}
