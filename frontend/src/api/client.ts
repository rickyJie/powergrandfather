import { apiErrorMessage } from '../lib/apiError'
import axios, { type AxiosRequestConfig, type AxiosResponse, type AxiosError } from 'axios'
import { installPerfLog } from '../lib/perfLog'
import {
  configureProbe,
  installVisibilityWatch,
  noteTransportOk,
  noteTransportSuspect,
  waitForTransport,
} from '../lib/transportGate'

export const http = axios.create({
  baseURL: '',
  timeout: 30000,
  // FastAPI expects repeated keys for list[str] Query params (?model=a&model=b).
  // Axios 1.x's default emits `model[]=a&model[]=b` which FastAPI ignores.
  paramsSerializer: {
    serialize: (params) => {
      const usp = new URLSearchParams()
      for (const [k, v] of Object.entries(params)) {
        if (v == null || v === '') continue
        if (Array.isArray(v)) v.forEach(x => usp.append(k, String(x)))
        else usp.append(k, String(v))
      }
      return usp.toString()
    },
  },
})

// C5 — always tag same-origin XHRs with the CSM client header. The backend
// requires this on /api/* (except a small exempt list — hooks, metrics,
// SSE) to force a CORS preflight for non-simple requests, which blocks
// form-encoded CSRF from a stray browser tab. Setting it here means every
// axios call in the SPA automatically qualifies.
http.interceptors.request.use((config) => {
  config.headers = config.headers ?? {}
  ;(config.headers as Record<string, string>)['X-CSM-Client'] = '1'
  return config
})

/**
 * `fetch` for /api/*, with the C5 header attached.
 *
 * The interceptor above only covers axios. A raw `window.fetch('/api/...')`
 * skips it and the backend answers 400 — the caller sees an opaque
 * `HTTP 400` and no hint that a header is missing. That is not hypothetical:
 * the workflows drawer, its Reload YAML button and both Schedule dialogs were
 * all broken this way, each one a separate copy of the same oversight.
 *
 * Prefer the typed clients in `api/*.ts`. Use this only where a raw fetch is
 * genuinely wanted (streaming, `res.ok` handling), and never call `fetch` on
 * an /api/ path directly.
 */
export function apiFetch(input: string, init: RequestInit = {}) {
  return fetch(input, {
    ...init,
    headers: { ...(init.headers ?? {}), 'X-CSM-Client': '1' },
  })
}

// Latency instrumentation: times every request, tags it with X-Request-Id (the
// backend logs the same id), records failures always + everything in verbose
// mode. Inspect via window.__csmPerf in the console. See lib/perfLog.ts.
installPerfLog(http, 'web')

// Transport gate. Installed on the instance rather than in each caller because
// the bursts it exists for come from SEVEN pollers resuming at once — gating
// any one of them would just leave the other six to produce the burst. The
// interceptor is async, which axios supports; in the common case
// `waitForTransport` returns synchronously and this costs a comparison.
// Registered AFTER installPerfLog on purpose: axios runs request interceptors
// in reverse registration order, so the gate opens before perfLog stamps its
// start time and a held request is not recorded as a slow one.
configureProbe(() => http.get('/api/health', { timeout: 2000 }))
http.interceptors.request.use(async (config) => {
  const url = (config.baseURL || '') + (config.url || '')
  await waitForTransport(url)
  return config
})
http.interceptors.response.use(
  (resp) => {
    noteTransportOk()
    return resp
  },
  (error: AxiosError) => {
    // A status code is an ANSWER, and answers only arrive over a working path.
    // Only a missing response says anything about the transport.
    if (error.response) noteTransportOk()
    else noteTransportSuspect()
    return Promise.reject(error)
  },
)
if (typeof document !== 'undefined') installVisibilityWatch()

// Fast-fail poll timeout. The global 30s timeout is right for one-shot user
// actions (resume ~15s, DELETE ladder ~15s), but WRONG for high-frequency poll
// GETs over an SSH tunnel: perf.log shows a single forwarded connection can
// wedge mid-response for the full 30s while SIBLING connections keep working
// (queue/ttfb/download all <150ms, yet axios total=30003ms).
//
// 2000, not the 8000 this shipped with, and the reason is stronger than "fail
// faster". Measured 2026-09-10: a wedged request is not lost, it is DELIVERED
// AT THE MOMENT THE CLIENT ABORTS. Requests that gave up at 8s reached the
// server at +8.11s (245 samples); at 9s, +8.98s; at 30s, +30.18s — the arrival
// tracks the timeout and nothing else, with clock skew bounded at 0.05s. The
// abort is therefore not damage control, it is the recovery mechanism, and
// this constant is how long recovery takes.
//
// 2000 is ~30x the 66ms median the server actually spent on those same
// requests, and clears every measured p95 that uses this path: /api/sessions
// 276ms, /api/worktime/live 316ms, /api/sessions/:id 432ms. The one endpoint
// that does not fit is /api/sessions/:id/changes at 1503ms p95, which passes
// its own timeout — see SLOW_POLL_TIMEOUT_MS.
export const POLL_TIMEOUT_MS = 2000

/**
 * For poll GETs whose server-side p95 is genuinely near a second — currently
 * only `/api/sessions/:id/changes` (1503ms measured). Aborting those at 2s
 * would abandon work that was about to land and turn a slow answer into a
 * retry storm.
 */
export const SLOW_POLL_TIMEOUT_MS = 4000

/** Pause between attempts, indexed by the attempt just finished. Not zero:
 *  an instant retry into a path that is briefly gone (the burst mode) just
 *  spends the second attempt too. The mobile client has retried on this shape
 *  from the start and logged 470 failures against the desktop's 5187 over the
 *  same three weeks. */
const POLL_RETRY_DELAYS_MS = [400, 800]

/**
 * Worst-case wall time ONE `pollGet` can legitimately consume: every attempt
 * plus the pauses between them.
 *
 * Anything that races a timer against work containing a `pollGet` must allow
 * at least this much, or it cuts off a recovery that was about to succeed.
 * Exported so callers derive their deadline instead of hard-coding a second
 * number — which is exactly how the Sessions list ended up flashing
 * "list refresh retry timed out" on a 10s gate wrapped around a 16s budget,
 * turning a tunnel blip that pollGet handles into a user-visible banner.
 */
export const POLL_GET_MAX_MS =
  POLL_TIMEOUT_MS * (POLL_RETRY_DELAYS_MS.length + 1) +
  POLL_RETRY_DELAYS_MS.reduce((a, b) => a + b, 0)

/**
 * GET for high-frequency polls (session list, worktime/live). Fails fast at
 * POLL_TIMEOUT_MS and retries on a transient error (no response / abort).
 *
 * The retry is the recovery, in a stronger sense than "try again": a wedged
 * request is delivered to the server the instant this abort fires (measured —
 * see POLL_TIMEOUT_MS), and the browser discards the abandoned connection, so
 * the next attempt is issued on a fresh one. Three attempts inside ~7s
 * replaces the old two inside 16s. Only for idempotent GETs — never wrap
 * writes with this.
 */
export async function pollGet<T = unknown>(
  url: string,
  config: AxiosRequestConfig = {},
): Promise<AxiosResponse<T>> {
  const cfg: AxiosRequestConfig = { ...config, timeout: config.timeout ?? POLL_TIMEOUT_MS }
  for (let attempt = 0; ; attempt++) {
    try {
      return await http.get<T>(url, cfg)
    } catch (e) {
      const err = e as AxiosError
      // Only retry transient transport failures (timeout / no response). A real
      // 4xx/5xx is a genuine answer — surface it instead of masking with a retry.
      const transient = !err.response || err.code === 'ECONNABORTED'
      if (!transient || attempt >= POLL_RETRY_DELAYS_MS.length) throw e
      await new Promise((r) => setTimeout(r, POLL_RETRY_DELAYS_MS[attempt]))
    }
  }
}

export function wsUrl(path: string): string {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${location.host}${path}`
}

/**
 * Normalise any thrown error from an axios call into a display string.
 *
 * Kept as a re-export rather than a second implementation: this used to be a
 * near-copy of `apiErrorMessage`, including its own FastAPI-422 array
 * handling, and the two drifted. `apiErrorMessage` now owns the precedence
 * rules (and is unit-tested); this name stays because ~14 call sites use it.
 */
export { apiErrorMessage as formatApiError }
