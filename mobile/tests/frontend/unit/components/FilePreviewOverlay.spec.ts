import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import Vant, { showImagePreview } from "vant";

import FilePreviewOverlay from "../../../../frontend/src/components/FilePreviewOverlay.vue";

vi.mock("vant", async (importOriginal) => {
  const actual = await importOriginal<typeof import("vant")>();
  return { ...actual, showImagePreview: vi.fn() };
});

describe("FilePreviewOverlay", () => {
  beforeEach(() => {
    vi.mocked(showImagePreview).mockClear();
  });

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
    // `embed=1` drops the framed page's own header and context bar — this
    // overlay already draws the filename, the parent path and a back button.
    expect(wrapper.find("iframe.preview-frame").attributes("src")).toBe(
      "/api/files/preview?path=%2Frepo%2Fsrc%2Fapp.py&session_id=session%20one&embed=1&preview_revision=1",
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

    wrapper.vm.onMenuSelect({ name: "Refresh" });
    await flushPromises();

    expect(wrapper.find("iframe").attributes("src")).not.toBe(before);
  });

  it("opens a separate tab WITHOUT embed, where the shell header is the only chrome", async () => {
    const open = vi.fn().mockReturnValue({});
    vi.stubGlobal("open", open);
    const wrapper = mount(FilePreviewOverlay, {
      props: { sid: "s1", path: "/repo/notes.md", show: true },
      global: { plugins: [Vant], stubs: { teleport: true } },
    });
    await flushPromises();

    // A toolbar button, not a menu item: on a phone this is how you read a
    // paper properly, and two taps behind an ellipsis is where it was.
    await wrapper.find('[aria-label="Open in browser"]').trigger("click");

    expect(open).toHaveBeenCalledOnce();
    const url = open.mock.calls[0][0] as string;
    expect(url).toContain("path=%2Frepo%2Fnotes.md");
    expect(url).not.toContain("embed=1");
    // Absolute: the Android shell hands this to an Intent, which has no base
    // url to resolve a relative one against.
    expect(url.startsWith("http")).toBe(true);
    vi.unstubAllGlobals();
  });

  it("sends a PDF to the browser's own viewer, not back into ours", async () => {
    // The point of leaving the app is the native viewer — pinch-zoom, share,
    // save. The preview shell would answer with our vendored pdf.js, i.e.
    // exactly what the user was trying to get away from.
    const open = vi.fn().mockReturnValue({});
    vi.stubGlobal("open", open);
    const wrapper = mount(FilePreviewOverlay, {
      props: { sid: "s1", path: "/papers/2110.07058.pdf", show: true },
      global: { plugins: [Vant], stubs: { teleport: true } },
    });
    await flushPromises();

    await wrapper.find('[aria-label="Open in browser"]').trigger("click");

    expect(open.mock.calls[0][0]).toContain("/api/files/raw?");
    vi.unstubAllGlobals();
  });

  it("carries the access token, because another browser has another cookie jar", async () => {
    localStorage.setItem("csm_access_token", "tok 1");
    const open = vi.fn().mockReturnValue({});
    vi.stubGlobal("open", open);
    const wrapper = mount(FilePreviewOverlay, {
      props: { sid: "s1", path: "/repo/notes.md", show: true },
      global: { plugins: [Vant], stubs: { teleport: true } },
    });
    await flushPromises();

    await wrapper.find('[aria-label="Open in browser"]').trigger("click");

    expect(open.mock.calls[0][0]).toContain("token=tok%201");
    localStorage.removeItem("csm_access_token");
    vi.unstubAllGlobals();
  });

  it("keeps copy-path and download reachable after the framed header goes", async () => {
    // `embed` removes the shell's own header, which carried both. They were
    // never the DUPLICATED part — the filename and the back button were — so
    // dropping them with it would have been a straight loss of function.
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const clicked: string[] = [];
    const realCreate = document.createElement.bind(document);
    vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
      const el = realCreate(tag);
      if (tag === "a") el.click = () => clicked.push(el.getAttribute("download") ?? "");
      return el;
    });

    const wrapper = mount(FilePreviewOverlay, {
      props: { sid: "s1", path: "/repo/src/app.py", show: true },
      global: { plugins: [Vant], stubs: { teleport: true } },
    });
    await flushPromises();

    wrapper.vm.onMenuSelect({ name: "Copy path" });
    await flushPromises();
    expect(writeText).toHaveBeenCalledWith("/repo/src/app.py");

    wrapper.vm.onMenuSelect({ name: "Download" });
    // An anchor with `download`, not window.open: /api/files/raw serves
    // `Content-Disposition: inline` so the HTML preview's iframe can render
    // what it fetches, and only the attribute overrides that.
    expect(clicked).toEqual(["app.py"]);

    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("hands an image to the native viewer instead of framing it", async () => {
    // Pinch-zoom scales the TOP-level page, so an image inside the iframe can
    // never be magnified however the shell styles it. The native viewer gets
    // pinch, double-tap and drag for free.
    const wrapper = mount(FilePreviewOverlay, {
      props: { sid: "s1", path: "/repo/docs/screenshot.PNG", show: true },
      global: { plugins: [Vant], stubs: { teleport: true } },
    });
    await flushPromises();

    expect(showImagePreview).toHaveBeenCalledOnce();
    expect(vi.mocked(showImagePreview).mock.calls[0][0]).toMatchObject({
      images: ["/api/files/raw?path=%2Frepo%2Fdocs%2Fscreenshot.PNG"],
    });
    // …and this overlay steps aside rather than sitting behind it.
    expect(wrapper.emitted("update:show")?.at(-1)).toEqual([false]);
  });

  it("keeps non-image files in the shell", async () => {
    mount(FilePreviewOverlay, {
      props: { sid: "s1", path: "/repo/pngwriter.py", show: true },
      global: { plugins: [Vant], stubs: { teleport: true } },
    });
    await flushPromises();

    // A filename that merely CONTAINS an image extension is not an image.
    expect(showImagePreview).not.toHaveBeenCalled();
  });
});
