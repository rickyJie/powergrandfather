/**
 * One place that decides whether the path to the backend is currently usable,
 * so the seven independent pollers in this SPA stop each discovering that on
 * their own.
 *
 * The failure it exists for, measured 2026-09-10 over three weeks of paired
 * client/server `perf.log` records:
 *
 *   573 of the desktop's 1231 recent failures arrive in BURSTS — 20 to 60 of
 *   them inside 16-57 seconds, each rejected in ~17ms (a refusal, not a wait),
 *   and NONE of them reach the server. The backend is provably alive through
 *   the whole window: hook posts, which travel over loopback and never touch
 *   the tunnel, are answered in 5-8ms throughout. 85% of these bursts follow
 *   the browser having been silent for 30 minutes or more — the laptop slept,
 *   or the tab sat in the background, and the forwarded connection did not
 *   survive it. `navigator.onLine` reported `true` for 100% of them, which is
 *   why it is not the signal here.
 *
 * What made it a burst rather than one error was the shape of the client: six
 * `visibilitychange` handlers plus their timers all resume at once and fire
 * their whole fleet into a path that is not there yet. So the fix is not a
 * better retry — it is a single gate the fleet waits behind while ONE probe
 * finds out. `/api/health` is the probe because it is the cheapest endpoint
 * that proves the whole path; a failed probe costs one line in the log instead
 * of 37 red rows in the UI.
 *
 * Note the probe is not immune to the other failure mode (a request that
 * stalls until the client aborts it — see the `--timeout-keep-alive` note in
 * CLAUDE.md). That is deliberate and harmless: the abort is what frees the
 * stuck connection, so a short probe timeout plus a retry IS the recovery.
 */

const PROBE_PATH = '/api/health'

/** How long the tab must have been hidden before its return is treated as a
 *  resumption rather than a glance. Below this the connections are almost
 *  certainly still good and probing would just add a request. */
export const RESUME_STALE_MS = 60_000

/** A success this recent is taken as proof the path works, without probing. */
const TRUST_WINDOW_MS = 10_000

/** Give up holding the fleet after this long and let requests through to fail
 *  honestly. A gate that never opens is a spinner that never ends, which is a
 *  worse bug than the one it replaces. */
const PROBE_BUDGET_MS = 30_000

/** Backoff between probes. Starts at 0 so a healthy path costs one round trip. */
const PROBE_DELAYS_MS = [0, 500, 1000, 2000, 4000, 4000, 4000, 4000]

const PROBE_TIMEOUT_MS = 2000

let lastKnownGood = Date.now()
let probing: Promise<void> | null = null
let hiddenSince: number | null = null

/** Injected so this module does not import the axios instance that installs
 *  it — that would be a cycle. */
type Probe = () => Promise<unknown>
let probeRequest: Probe | null = null

export function configureProbe(fn: Probe): void {
  probeRequest = fn
}

/** A response came back, whatever its status — the path works. A 4xx/5xx is an
 *  answer, and answers only travel over a working connection. */
export function noteTransportOk(): void {
  lastKnownGood = Date.now()
}

/** No response at all: timeout, refusal, abort. Not a status code. */
export function noteTransportSuspect(): void {
  lastKnownGood = 0
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function probeUntilReady(): Promise<void> {
  const deadline = Date.now() + PROBE_BUDGET_MS
  for (let i = 0; ; i++) {
    if (i > 0) await sleep(PROBE_DELAYS_MS[Math.min(i, PROBE_DELAYS_MS.length - 1)])
    if (!probeRequest) return
    try {
      await probeRequest()
      lastKnownGood = Date.now()
      return
    } catch {
      if (Date.now() >= deadline) {
        // Out of budget. Open the gate anyway: the caller's own error is more
        // useful to the user than an indefinite wait, and it will mark the
        // transport suspect again on its way out.
        lastKnownGood = Date.now()
        return
      }
    }
  }
}

/**
 * Resolve when the path is believed usable. Returns immediately in the common
 * case — this is on the hot path of every request.
 */
export function waitForTransport(url: string): Promise<void> | void {
  // The probe cannot wait for itself, and a health check is exactly what you
  // want to go through when everything else is held.
  if (url.includes(PROBE_PATH)) return
  if (Date.now() - lastKnownGood < TRUST_WINDOW_MS) return
  probing ??= probeUntilReady().finally(() => {
    probing = null
  })
  return probing
}

/**
 * Watch for the tab coming back after a long absence. This is the trigger the
 * bursts actually correlate with; a resumption is the one moment the pool is
 * reliably stale.
 */
export function installVisibilityWatch(doc: Document = document): () => void {
  const onChange = () => {
    if (doc.hidden) {
      hiddenSince = Date.now()
      return
    }
    const away = hiddenSince === null ? 0 : Date.now() - hiddenSince
    hiddenSince = null
    if (away >= RESUME_STALE_MS) noteTransportSuspect()
  }
  doc.addEventListener('visibilitychange', onChange)
  return () => doc.removeEventListener('visibilitychange', onChange)
}

/** Test seam — reset module state between cases. */
export function __resetTransportGate(): void {
  lastKnownGood = Date.now()
  probing = null
  hiddenSince = null
}
