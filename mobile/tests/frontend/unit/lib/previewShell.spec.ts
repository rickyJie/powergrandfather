/** The file-preview shell is served by the backend (`backend/csm/api/_assets/`)
 *  but on a phone it is only ever seen through `FilePreviewOverlay`'s iframe,
 *  so its behaviour is tested here, next to the thing that frames it.
 *
 *  What is worth testing is the part that only exists for narrow screens: the
 *  TOC sidebar is `display: none` below 900px, and dropping it without a
 *  replacement left long Markdown — 20% of what gets opened — with no
 *  navigation at all. `mountTocSheet` moves the very same list into a bottom
 *  sheet, and "the same list" is the load-bearing detail: the scroll-spy
 *  observer holds references to those exact <a> nodes.
 */
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { beforeEach, describe, expect, it } from "vitest";

/** Walk up from the working directory rather than resolving against
 *  `import.meta.url`: vitest rewrites module URLs, so that is not a `file:`
 *  URL here. Walking up works whichever directory the suite is started from. */
function repoFile(relative: string): string {
  let dir = process.cwd();
  for (let i = 0; i < 8; i++) {
    const candidate = resolve(dir, relative);
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  throw new Error(`could not locate ${relative} above ${process.cwd()}`);
}

const PREVIEW_JS = readFileSync(
  repoFile("backend/csm/api/_assets/preview.js"),
  "utf8",
);

/** The markup shape the Python shell emits for a rendered Markdown file. */
const MD_PAGE = `
  <div class="body">
    <div class="md-layout">
      <div class="md-body">
        <h1>Title</h1><p>intro</p>
        <h2>Section A</h2><p>a</p>
        <h2>Section B</h2><p>b</p>
        <h3>B.1</h3><p>c</p>
      </div>
      <div class="md-toc" id="md-toc"></div>
    </div>
  </div>
  <div id="toast" class="toast"><span></span></div>
`;

/** jsdom has no matchMedia; the shell guards on it, so without a stub every
 *  narrow-screen path would silently no-op and the test would pass empty. */
function stubMatchMedia(narrow: boolean) {
  const listeners: Array<(e: { matches: boolean }) => void> = [];
  (window as unknown as Record<string, unknown>).matchMedia = (query: string) => ({
    matches: query.includes("max-width") ? narrow : !narrow,
    media: query,
    addEventListener: (_: string, fn: (e: { matches: boolean }) => void) =>
      listeners.push(fn),
    removeEventListener: () => {},
    addListener: (fn: (e: { matches: boolean }) => void) => listeners.push(fn),
    removeListener: () => {},
  });
  return listeners;
}

function run() {
  // eslint-disable-next-line no-new-func
  new Function(PREVIEW_JS)();
}

describe("preview shell: TOC on a narrow screen", () => {
  beforeEach(() => {
    document.body.innerHTML = MD_PAGE;
    document.documentElement.className = "";
  });

  it("moves the sidebar list into a sheet and shows the button", () => {
    stubMatchMedia(true);
    run();

    const fab = document.querySelector(".toc-fab");
    expect(fab).not.toBeNull();
    expect(fab!.classList.contains("visible")).toBe(true);

    const moved = document.querySelectorAll(".toc-sheet-list a");
    // One per heading, plus the "back to top" link that ships with the list.
    expect(moved.length).toBeGreaterThanOrEqual(4);
    expect(document.querySelector("#md-toc")!.children.length).toBe(0);
  });

  it("opens on tap and closes when a heading is chosen", () => {
    stubMatchMedia(true);
    run();

    const fab = document.querySelector(".toc-fab") as HTMLElement;
    const sheet = document.querySelector(".toc-sheet") as HTMLElement;
    expect(sheet.classList.contains("open")).toBe(false);

    fab.click();
    expect(sheet.classList.contains("open")).toBe(true);

    (document.querySelector(".toc-sheet-list a") as HTMLElement).click();
    expect(sheet.classList.contains("open")).toBe(false);
  });

  it("leaves the sidebar alone when it fits", () => {
    stubMatchMedia(false);
    run();

    // The list stays where it was and the floating button stays hidden —
    // otherwise a desktop preview would grow a phone control.
    expect(document.querySelector("#md-toc")!.children.length).toBeGreaterThan(0);
    expect(document.querySelector(".toc-sheet-list")!.children.length).toBe(0);
    expect(document.querySelector(".toc-fab")!.classList.contains("visible")).toBe(
      false,
    );
  });

  it("hands the list back if the viewport grows past the breakpoint", () => {
    const listeners = stubMatchMedia(true);
    run();
    expect(document.querySelector("#md-toc")!.children.length).toBe(0);

    // Tablet rotation. Without this the sidebar would come back empty.
    listeners.forEach((fn) => fn({ matches: false }));

    expect(document.querySelector("#md-toc")!.children.length).toBeGreaterThan(0);
    expect(document.querySelector(".toc-fab")!.classList.contains("visible")).toBe(
      false,
    );
  });

  it("does not build a sheet for a document with one heading", () => {
    document.body.innerHTML = MD_PAGE.replace(
      /<h2>Section A<\/h2><p>a<\/p>\s*<h2>Section B<\/h2><p>b<\/p>\s*<h3>B\.1<\/h3><p>c<\/p>/,
      "",
    );
    stubMatchMedia(true);
    run();

    expect(document.querySelector(".toc-fab")).toBeNull();
    expect(document.querySelector(".md-layout")!.classList).toContain("md-no-toc");
  });
});

describe("preview shell: touch affordances", () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div class="body"><div class="md-body">
        <pre><code>x = 1</code></pre>
      </div></div>
      <div id="toast" class="toast"><span></span></div>
    `;
  });

  it("shows the in-Markdown copy button when there is no hover", () => {
    stubMatchMedia(true); // '(hover: hover)' does not include max-width → false
    run();

    const btn = document.querySelector(".md-body pre .icon-btn") as HTMLElement;
    expect(btn).not.toBeNull();
    // It used to be revealed by `mouseenter` only, which on a phone is never:
    // the button existed on every fenced block and was invisible on all of them.
    expect(btn.style.opacity).toBe("1");
  });

  it("keeps the hover reveal where there is a pointer", () => {
    stubMatchMedia(false); // '(hover: hover)' → true
    run();

    const btn = document.querySelector(".md-body pre .icon-btn") as HTMLElement;
    expect(btn.style.opacity).toBe("0");
  });
});

describe("preview shell: the wrap toggle is remembered", () => {
  beforeEach(() => {
    localStorage.clear();
    document.body.innerHTML = `
      <div class="body"><div class="code-container">
        <div class="code-toolbar">
          <button data-copy-code>Copy</button>
          <button data-toggle-wrap>Wrap</button>
        </div>
        <div class="code-scroll"><div class="pyghi"><pre>x = 1</pre></div></div>
      </div></div>
      <div id="toast" class="toast"><span></span></div>
    `;
    stubMatchMedia(true);
  });

  it("starts unwrapped, because wrapping loses the indentation", () => {
    run();
    expect(document.querySelector(".code-scroll")!.classList).not.toContain("wrap");
  });

  it("carries the choice to the next file opened", () => {
    run();
    (document.querySelector("[data-toggle-wrap]") as HTMLElement).click();
    expect(document.querySelector(".code-scroll")!.classList).toContain("wrap");

    // Re-open: fresh document, same storage.
    const markup = document.body.innerHTML;
    document.body.innerHTML = markup.replace(/ wrap/g, "");
    run();
    expect(document.querySelector(".code-scroll")!.classList).toContain("wrap");
  });
});
