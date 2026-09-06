import { describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import Vant from "vant";

import MessageBubble from "../../../../frontend/src/components/message-stream/MessageBubble.vue";

describe("MessageBubble file links", () => {
  it("emits a preview target instead of navigating away", async () => {
    const wrapper = mount(MessageBubble, {
      props: {
        role: "assistant",
        text: "Open [app.py](/repo/src/app.py:12)",
      },
      global: { plugins: [Vant] },
    });
    await flushPromises();

    await vi.waitFor(() => {
      expect(wrapper.find("a[data-file-path]").exists()).toBe(true);
    });
    const link = wrapper.find("a[data-file-path]");
    await link.trigger("click");

    expect(wrapper.emitted("previewFile")).toEqual([
      [{ path: "/repo/src/app.py", line: 12 }],
    ]);
  });
});
