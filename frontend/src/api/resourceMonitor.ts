import { pollGet } from './client'

export type ClusterResourceMetric = {
  total: number
  allocated: number
  unallocated: number
  used_now: number
  reclaimable: number
}

export type PersonalResourceMetric = {
  used_now: number
  allocated: number
}

export type ResourcePoolKey = '4090' | 'l20' | 'h20' | 'killable_cpu'

export type ResourcePool = {
  cpu: ClusterResourceMetric
  gpu: ClusterResourceMetric | null
}

export type PersonalResourcePool = {
  cpu: PersonalResourceMetric
  gpu: PersonalResourceMetric | null
}

export type ResourceMonitorSnapshot = {
  totals: {
    cpu: ClusterResourceMetric
    gpu: ClusterResourceMetric
  }
  pools: Record<ResourcePoolKey, ResourcePool>
  mine: {
    namespace: string
    active: boolean
    pod_count: number
    totals: {
      cpu: PersonalResourceMetric
      gpu: PersonalResourceMetric
    }
    by_pool: Record<ResourcePoolKey, PersonalResourcePool>
  }
  source_timestamps: {
    capacity: string | null
    summary: string | null
    mine: string | null
  }
  fetched_at: string
  stale: boolean
  refresh_error: string | null
}

export const resourceMonitorApi = {
  current: async (): Promise<ResourceMonitorSnapshot> =>
    (await pollGet<ResourceMonitorSnapshot>('/api/resource-monitor/current', {
      // Backend's upstream timeout is 8s; leave enough room for it to return a
      // stale snapshot or a structured 503 before the browser abandons the GET.
      timeout: 12_000,
    })).data,
}
