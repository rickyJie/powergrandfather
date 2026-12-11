import { randomUUID } from 'node:crypto'
import { readFileSync, renameSync, writeFileSync } from 'node:fs'
import { Plugin } from '@opencode/plugin/tui'

export default Plugin.define({
  id: 'pgf-opencode-session-observer',
  setup(context) {
    const target = process.env.CSM_OPENCODE_IDENTITY_FILE
    const managed = process.env.CSM_OPENCODE_SESSION_ID
    if (!target || !managed) return

    let startTicks
    try {
      startTicks = readFileSync('/proc/self/stat', 'utf8').split(')').at(-1).trim().split(/\s+/)[19]
    } catch {
      return
    }
    let lastSession
    function report() {
      try {
        const route = context.ui.router.current()
        if (route?.type !== 'session' || !/^ses_[A-Za-z0-9]+$/.test(route.sessionID)) return
        if (lastSession === route.sessionID) return
        const temporary = `${target}.${randomUUID()}.tmp`
        writeFileSync(temporary, JSON.stringify({
          managed, pid: process.pid, start_ticks: startTicks,
          native: route.sessionID, selected_at: Date.now(),
        }), { mode: 0o600, flag: 'wx' })
        renameSync(temporary, target)
        lastSession = route.sessionID
      } catch {
        // Identity observation must not interrupt the terminal.
      }
    }
    report()
    const timer = setInterval(report, 200)
    timer.unref?.()
    return () => clearInterval(timer)
  },
})
