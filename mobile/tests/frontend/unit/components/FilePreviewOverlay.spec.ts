import { describe, expect, it } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import Vant from "vant";

import FilePreviewOverlay from "../../../../frontend/src/components/FilePreviewOverlay.vue";

describe("FilePreviewOverlay", () => {
  it("loads the latest linked file in the current session context", async () => {
    const wrapper = mount(FilePreviewOverlay, {
      props: {
        sid: "session one",
        path: "/repo/src/app.py",
        line: 12,
        show: true,
      },
      global: {
        plugins: [Vant],
        stubs: { teleport: true },
      },
    });
    await flushPromises();

    expect(wrapper.text()).toContain("app.py:12");
    expect(wrapper.find("iframe.preview-frame").attributes("src")).toBe(
      "/api/files/preview?path=%2Frepo%2Fsrc%2Fapp.py&session_id=session%20one&preview_revision=1",
    );
  });

  it("reloads the preview on demand so changed content can be fetched", async () => {
    const wrapper = mount(FilePreviewOverlay, {
      props: { sid: "s1", path: "README.md", show: true },
      global: { plugins: [Vant], stubs: { teleport: true } },
    });
    await flushPromises();
    await wrapper.find("iframe").trigger("load");
    const before = wrapper.find("iframe").attributes("src");

    await wrapper.find('[aria-label="Refresh preview"]').trigger("click");
    await flushPromises();

    expect(wrapper.find("iframe").attributes("src")).not.toBe(before);
  });
});
