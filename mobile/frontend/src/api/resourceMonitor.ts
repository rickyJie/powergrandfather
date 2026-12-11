import { http } from "./client";

export type ClusterResourceMetric = {
  total: number;
  allocated: number;
  unallocated: number;
  used_now: number;
  reclaimable: number;
};

export type PersonalResourceMetric = {
  used_now: number;
  allocated: number;
};

export type ResourcePoolKey = "4090" | "l20" | "h20" | "killable_cpu";

export type ResourceMonitorSnapshot = {
  totals: {
    cpu: ClusterResourceMetric;
    gpu: ClusterResourceMetric;
  };
  pools: Record<
    ResourcePoolKey,
    { cpu: ClusterResourceMetric; gpu: ClusterResourceMetric | null }
  >;
  mine: {
    namespace: string;
    active: boolean;
    pod_count: number;
    totals: {
      cpu: PersonalResourceMetric;
      gpu: PersonalResourceMetric;
    };
    by_pool: Record<
      ResourcePoolKey,
      { cpu: PersonalResourceMetric; gpu: PersonalResourceMetric | null }
    >;
  };
  source_timestamps: {
    capacity: string | null;
    summary: string | null;
    mine: string | null;
  };
  fetched_at: string;
  stale: boolean;
  refresh_error: string | null;
};

export const resourceMonitorApi = {
  current: async (): Promise<ResourceMonitorSnapshot> =>
    (await http.get<ResourceMonitorSnapshot>("/api/resource-monitor/current", {
      timeout: 10_000,
    })).data,
};
