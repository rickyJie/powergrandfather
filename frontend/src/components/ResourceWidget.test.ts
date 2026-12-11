import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import ResourceWidget from './ResourceWidget.vue'
import { resourceMonitorApi, type ResourceMonitorSnapshot } from '../api/resourceMonitor'

vi.mock('../api/resourceMonitor', async (importOriginal) => {
  const original = await importOriginal<typeof import('../api/resourceMonitor')>()
  return {
    ...original,
    resourceMonitorApi: { current: vi.fn() },
  }
})

const metric = (total: number, allocated: number) => ({
  total,
  allocated,
  unallocated: total - allocated,
  used_now: 0,
  reclaimable: 0,
})
const mine = (used_now = 0, allocated = 0) => ({ used_now, allocated })

function snapshot(): ResourceMonitorSnapshot {
  return {
    totals: { cpu: metric(9048, 3635), gpu: metric(408, 256) },
    pools: {
      '4090': { cpu: metric(5012, 2155), gpu: metric(256, 177) },
      l20: { cpu: metric(2896, 1034), gpu: metric(112, 60) },
      h20: { cpu: metric(900, 374), gpu: metric(40, 19) },
      killable_cpu: { cpu: metric(240, 72), gpu: null },
    },
    mine: {
      namespace: 'ws-wangyonglong',
      active: true,
      pod_count: 1,
      totals: { cpu: mine(2.5, 8), gpu: mine(0.7, 1) },
      by_pool: {
        '4090': { cpu: mine(2.5, 8), gpu: mine(0.7, 1) },
        l20: { cpu: mine(), gpu: mine() },
        h20: { cpu: mine(), gpu: mine() },
        killable_cpu: { cpu: mine(), gpu: null },
      },
    },
    source_timestamps: {
      capacity: '2026-08-28T03:42:58',
      summary: '2026-08-28T03:42:58',
      mine: '2026-08-28T03:42:58',
    },
    fetched_at: '2026-08-28T03:42:59Z',
    stale: false,
    refresh_error: null,
  }
}

describe('ResourceWidget', () => {
  it('shows aggregate CPU, split GPUs, personal usage and full pool details', async () => {
    vi.mocked(resourceMonitorApi.current).mockResolvedValue(snapshot())
    const wrapper = mount(ResourceWidget)
    await flushPromises()

    const free = wrapper.find('.free-half').text()
    expect(free).toContain('CPU')
    expect(free).toContain('4090')
    expect(free).toContain('79')
    expect(free).toContain('L20')
    expect(free).toContain('52')
    expect(free).toContain('H20')
    expect(free).toContain('21')

    const rows = wrapper.findAll('tbody tr').map((row) => row.text())
    expect(rows).toHaveLength(4)
    expect(rows.some((row) => row.includes('可杀 CPU') && row.includes('168'))).toBe(true)
    wrapper.unmount()
  })

  it('spells out the personal metrics instead of C.../G... codes', async () => {
    // `C2.5/8 · G0.7/1` put four numbers in one blob and re-encoded CPU as a
    // letter three chips away from where the same row spells it in full.
    vi.mocked(resourceMonitorApi.current).mockResolvedValue(snapshot())
    const wrapper = mount(ResourceWidget)
    await flushPromises()

    const mine = wrapper.find('.mine-half')
    const gauges = mine.findAll('.gauge')
    expect(gauges.map((g) => g.find('small').text())).toEqual(['CPU', 'GPU'])
    // The denominator is its own element so it can recede — the live number is
    // what the eye should land on.
    expect(gauges[0].find('b').text()).toBe('2.5')
    expect(gauges[0].find('i').text()).toBe('/8')
    expect(gauges[1].find('b').text()).toBe('0.7')
    expect(gauges[1].find('i').text()).toBe('/1')
    expect(mine.text()).not.toContain('C2.5')
    expect(mine.text()).not.toContain('G0.7')

    // The ratio is drawn, not left as mental arithmetic: 2.5/8 and 0.7/1.
    const widths = gauges.map((g) => (g.find('.gauge-fill').element as HTMLElement).style.width)
    expect(widths).toEqual(['31.25%', '70%'])
    wrapper.unmount()
  })

  it('renders held-nothing as — rather than 0/0', async () => {
    // A CPU-only pod holds no GPU. `0/0` reads like a measurement; it is the
    // absence of one, and it was the noisiest thing in the old blob.
    const cpuOnly = snapshot()
    cpuOnly.mine.totals.gpu = { used_now: 0, allocated: 0 }
    vi.mocked(resourceMonitorApi.current).mockResolvedValue(cpuOnly)
    const wrapper = mount(ResourceWidget)
    await flushPromises()

    const gpu = wrapper.findAll('.mine-half .gauge')[1]
    expect(gpu.text()).toContain('—')
    expect(gpu.text()).not.toContain('0/0')
    expect((gpu.find('.gauge-fill').element as HTMLElement).style.width).toBe('0%')
    wrapper.unmount()
  })

  it('clamps the bar when usage bursts past the request', async () => {
    // limit > request is routine under k8s, so overflow is not an anomaly to
    // colour — but the bar must not run past its track either.
    const bursting = snapshot()
    bursting.mine.totals.cpu = { used_now: 12, allocated: 8 }
    vi.mocked(resourceMonitorApi.current).mockResolvedValue(bursting)
    const wrapper = mount(ResourceWidget)
    await flushPromises()

    const cpu = wrapper.findAll('.mine-half .gauge')[0]
    expect((cpu.find('.gauge-fill').element as HTMLElement).style.width).toBe('100%')
    expect(cpu.text()).toContain('12')
    expect(cpu.text()).toContain('/8')
    wrapper.unmount()
  })

  it('names the guessed namespace rather than rendering it as zero usage', async () => {
    // `ws-<home dir name>` is a convention, not a fact. A wrong guess 404s and
    // zeroes every personal number, which is pixel-identical to a real
    // workspace running nothing — the one case the user has to act on.
    const missing = snapshot()
    missing.mine.active = false
    missing.mine.namespace = 'ws-newcomer'
    missing.mine.pod_count = 0
    missing.mine.totals = { cpu: mine(), gpu: mine() }
    vi.mocked(resourceMonitorApi.current).mockResolvedValue(missing)
    const wrapper = mount(ResourceWidget)
    await flushPromises()

    const summary = wrapper.find('summary').text()
    expect(summary).toContain('无 namespace')
    expect(summary).not.toContain('0/0')
    expect(wrapper.findAll('.mine-half .gauge')).toHaveLength(0)
    // Cluster-wide numbers are unaffected — only the personal half is unknown.
    expect(summary).toContain('4090')

    const foot = wrapper.find('.popover-foot').text()
    expect(foot).toContain('ws-newcomer')
    expect(foot).toContain('CSM_RESOURCE_MONITOR_NAMESPACE')
    wrapper.unmount()
  })

  it('polls slowly while collapsed and speeds up the moment it is opened', async () => {
    // Collapsed still shows the headline numbers, so it cannot stop polling —
    // but a header chip does not need 15s freshness, and every tick is one
    // more parallel request on the tunnel.
    vi.useFakeTimers()
    try {
      vi.mocked(resourceMonitorApi.current).mockResolvedValue(snapshot())
      // Counts accumulate across tests in this file; this one asserts on them.
      vi.mocked(resourceMonitorApi.current).mockClear()
      const wrapper = mount(ResourceWidget)
      await flushPromises()
      expect(resourceMonitorApi.current).toHaveBeenCalledTimes(1)

      // Half a minute in, a 15s cadence would already have fired twice.
      vi.advanceTimersByTime(30_000)
      await flushPromises()
      expect(resourceMonitorApi.current).toHaveBeenCalledTimes(1)

      // Opening refreshes at once rather than waiting out the slow tick.
      // Only assign `.open`: jsdom queues its own `toggle` as a TASK (not a
      // microtask), so also dispatching one by hand delivers the handler twice
      // and the second copy lands inside the advance below.
      const details = wrapper.find('details').element as HTMLDetailsElement
      details.open = true
      vi.advanceTimersByTime(0)
      await flushPromises()
      expect(resourceMonitorApi.current).toHaveBeenCalledTimes(2)

      vi.advanceTimersByTime(15_000)
      await flushPromises()
      expect(resourceMonitorApi.current).toHaveBeenCalledTimes(3)

      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })
})
