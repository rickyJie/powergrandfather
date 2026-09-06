import { describe, expect, it } from "vitest";

import { displaySessionTitle } from "@/lib/sessionTitle";

describe("displaySessionTitle", () => {
  it("shows only the first eight characters of an automatic title", () => {
    expect(
      displaySessionTitle({ title: "这是一个非常长的自动标题", title_manual: false }, "fallback"),
    ).toBe("这是一个非常长的");
  });

  it("keeps a manually chosen title intact", () => {
    expect(
      displaySessionTitle({ title: "这是用户手动设置的完整标题", title_manual: true }, "fallback"),
    ).toBe("这是用户手动设置的完整标题");
  });
});
