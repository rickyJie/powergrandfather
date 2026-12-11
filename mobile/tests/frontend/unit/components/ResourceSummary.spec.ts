import { describe, it, expect, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import MockAdapter from "axios-mock-adapter";
import ResourceSummary from "../../../../frontend/src/components/ResourceSummary.vue";
import { http } from "../../../../frontend/src/api/client";

function snapshot() {
  const metric = (total: number, allocated: number) => ({
    total,
    allocated,
    unallocated: total - allocated,
    used_now: 0,
    reclaimable: 0,
  });
  const mine = (used_now = 0, allocated = 0) => ({ used_now, allocated });
  return {
    totals: { cpu: metric(9048, 3635), gpu: metric(408, 256) },
    pools: {
      "4090": { cpu: metric(5012, 2155), gpu: metric(256, 177) },
      l20: { cpu: metric(2896, 1034), gpu: metric(112, 60) },
      h20: { cpu: metric(900, 374), gpu: metric(40, 19) },
      killable_cpu: { cpu: metric(240, 72), gpu: null },
    },
    mine: {
      namespace: "ws-wangyonglong",
      active: true,
      pod_count: 1,
      totals: { cpu: mine(2.5, 8), gpu: mine(0.7, 1) },
      by_pool: {
        "4090": { cpu: mine(2.5, 8), gpu: mine(0.7, 1) },
        l20: { cpu: mine(), gpu: mine() },
        h20: { cpu: mine(), gpu: mine() },
        killable_cpu: { cpu: mine(), gpu: null },
      },
    },
    source_timestamps: {
      capacity: "2026-08-28T03:42:58",
      summary: "2026-08-28T03:42:58",
      mine: "2026-08-28T03:42:58",
    },
    fetched_at: "2026-08-28T03:42:59Z",
    stale: false,
    refresh_error: null,
  };
}

describe("ResourceSummary", () => {
  let mock: MockAdapter;

  beforeEach(() => {
    mock = new MockAdapter(http);
    Object.defineProperty(document, "hidden", { value: false, configurable: true });
  });

  it("polls only when active and renders split GPU plus personal usage", async () => {
    mock.onGet("/api/resource-monitor/current").reply(200, snapshot());
    const wrapper = mount(ResourceSummary, { props: { active: false } });
    await flushPromises();
    expect(mock.history.get).toHaveLength(0);

    await wrapper.setProps({ active: true });
    await flushPromises();

    expect(mock.history.get).toHaveLength(1);
    const cluster = wrapper.find(".cluster-line").text();
    expect(cluster).toContain("CPU");
    expect(cluster).toContain("4090");
    expect(cluster).toContain("79");
    expect(cluster).toContain("L20");
    expect(cluster).toContain("52");
    expect(cluster).toContain("H20");
    expect(cluster).toContain("21");

    // The two rows mean opposite things — cluster = what's LEFT, personal =
    // what's BEING USED — so the personal one is spelled out in full and
    // carries a bar, instead of the old `C2.5/8 · G0.7/1` blob.
    const gauges = wrapper.findAll(".mine-pill .gauge");
    expect(gauges.map((g) => g.find("small").text())).toEqual(["CPU", "GPU"]);
    expect(gauges[0].find("b").text()).toBe("2.5");
    expect(gauges[0].find("u").text()).toBe("/8");
    expect(gauges[1].find("b").text()).toBe("0.7");
    expect(gauges[1].find("u").text()).toBe("/1");
    expect(
      gauges.map((g) => (g.find(".gauge-fill").element as HTMLElement).style.width),
    ).toEqual(["31.25%", "70%"]);
    expect(wrapper.find(".mine-pill").text()).not.toContain("C2.5");
    wrapper.unmount();
  });

  it("renders held-nothing as — rather than 0/0", async () => {
    // A CPU-only pod holds no GPU; `0/0` reads like a measurement when it is
    // the absence of one.
    const cpuOnly = snapshot();
    cpuOnly.mine.totals.gpu = { used_now: 0, allocated: 0 };
    mock.onGet("/api/resource-monitor/current").reply(200, cpuOnly);
    const wrapper = mount(ResourceSummary, { props: { active: true } });
    await flushPromises();

    const gpu = wrapper.findAll(".mine-pill .gauge")[1];
    expect(gpu.text()).toContain("—");
    expect(gpu.text()).not.toContain("0/0");
    wrapper.unmount();
  });

  it("names the guessed namespace rather than rendering it as zero usage", async () => {
    // `ws-<home dir name>` is a convention, not a fact. A wrong guess 404s and
    // zeroes every personal number, which is pixel-identical to a real
    // workspace running nothing — the one case the user has to act on.
    const missing = snapshot();
    missing.mine.active = false;
    missing.mine.namespace = "ws-newcomer";
    missing.mine.pod_count = 0;
    missing.mine.totals = {
      cpu: { used_now: 0, allocated: 0 },
      gpu: { used_now: 0, allocated: 0 },
    };
    mock.onGet("/api/resource-monitor/current").reply(200, missing);
    const wrapper = mount(ResourceSummary, { props: { active: true } });
    await flushPromises();

    const summary = wrapper.find("summary").text();
    expect(summary).toContain("ws-newcomer 不存在");
    expect(summary).not.toContain("Pods");
    // Cluster-wide numbers are unaffected — only the personal half is unknown.
    expect(summary).toContain("4090");
    expect(wrapper.find(".detail-foot").text()).toContain(
      "CSM_RESOURCE_MONITOR_NAMESPACE",
    );
    wrapper.unmount();
  });
});
