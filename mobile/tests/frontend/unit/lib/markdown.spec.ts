import { describe, it, expect } from "vitest";
import { fileTargetFromHref, renderMarkdown } from "@/lib/markdown";

describe("renderMarkdown", () => {
  it("renders headings, lists and inline code", async () => {
    const html = await renderMarkdown("# Title\n\n- one\n- two\n\nuse `x`");
    expect(html).toContain("<h1>Title</h1>");
    expect(html).toContain("<li>one</li>");
    expect(html).toContain("<code>x</code>");
  });

  it("syntax-highlights fenced code with Shiki (dual theme survives sanitise)", async () => {
    const html = await renderMarkdown("```python\nprint('hi')\n```");
    // Shiki wraps output in a .shiki <pre>, tokens carry inline colors …
    expect(html).toContain("shiki");
    expect(html).toMatch(/color:/);
    // … and the dark-theme CSS custom property is NOT stripped by DOMPurify,
    // so light/dark switching keeps working.
    expect(html).toContain("--shiki-dark");
  });

  it("neutralises raw HTML / script injection in message text", async () => {
    const html = await renderMarkdown(
      "hello <script>alert(1)</script> <img src=x onerror=alert(2)>"
    );
    // The markup is ESCAPED to inert text, never a live tag/handler.
    expect(html).not.toContain("<script>");
    expect(html).toContain("&lt;script&gt;");
    // No live element carrying the handler — the img is escaped too.
    expect(html).not.toContain("<img");
  });

  it("blocks javascript: links (no live js href)", async () => {
    const html = await renderMarkdown("[click](javascript:alert(1))");
    // markdown-it's validateLink rejects the URL → left as inert plain text,
    // never an anchor with a javascript: href.
    expect(html).not.toContain('href="javascript');
  });

  it("opens http links in a new tab with noopener", async () => {
    const html = await renderMarkdown("[site](https://example.com)");
    expect(html).toContain('target="_blank"');
    expect(html).toContain("noopener");
  });

  it("marks local file links for in-app preview and removes line suffixes", async () => {
    const html = await renderMarkdown("[app.py](/repo/src/app.py:42)");

    expect(html).toContain('data-file-path="/repo/src/app.py"');
    expect(html).toContain('data-file-line="42"');
    expect(html).not.toContain('target="_blank"');
  });

  it("recognises relative and existing backend preview links, but not app routes", () => {
    expect(fileTargetFromHref("src/main.ts#L9")).toEqual({ path: "src/main.ts", line: 9 });
    expect(
      fileTargetFromHref("/api/files/preview?path=%2Frepo%2FREADME.md&session_id=s1"),
    ).toEqual({ path: "/repo/README.md", line: null });
    expect(fileTargetFromHref("/s/session-id")).toBeNull();
    expect(fileTargetFromHref("https://example.com/report.md")).toBeNull();
  });
});

/**
 * Paths claude PRINTS rather than links. The desktop gets these from the xterm
 * link providers, which scan raw terminal lines; the phone has no terminal, so
 * without this rule a path in prose was inert text and the only way to open it
 * was to retype it somewhere else.
 */
describe("bare file paths in prose", () => {
  it.each([
    "报告 s3://example-bucket/reports/index.html。",
    "报告 `s3://example-bucket/reports/index.html`",
    "[报告](s3://example-bucket/reports/index.html)",
  ])("opens an OSS report in the same preview as local files", async (message) => {
    const html = await renderMarkdown(message);
    expect(html).toContain('href="/api/files/oss/view/example-bucket/reports/index.html"');
    expect(html).toContain('data-file-path="s3://example-bucket/reports/index.html"');
    expect(html).not.toContain('target="_blank"');
  });

  it("links an absolute path printed in a sentence", async () => {
    const html = await renderMarkdown(
      "• 完整文件路径：\n\n  /srv/reports/run-2026-09/index.html",
    );

    expect(html).toContain(
      'data-file-path="/srv/reports/run-2026-09/index.html"',
    );
    expect(html).not.toContain('target="_blank"');
  });

  it("carries a :line suffix through to the preview target", async () => {
    const html = await renderMarkdown("see backend/csm/api/files.py:32 for the branch");

    expect(html).toContain('data-file-path="backend/csm/api/files.py"');
    expect(html).toContain('data-file-line="32"');
  });

  it("keeps the surrounding prose intact", async () => {
    const html = await renderMarkdown("open ~/.zshrc.local then restart");

    expect(html).toContain("open ");
    expect(html).toContain(" then restart");
    expect(html).toContain('data-file-path="~/.zshrc.local"');
  });

  it("links a path written as inline code, keeping the code span", async () => {
    const html = await renderMarkdown("edit `backend/csm/api/files.py` first");

    expect(html).toMatch(/<a[^>]*data-file-path="backend\/csm\/api\/files\.py"[^>]*>\s*<code>/);
  });

  it("leaves an inline code span that is not purely a path alone", async () => {
    const html = await renderMarkdown("run `pytest tests/unit/test_files_api.py -k embed`");

    expect(html).not.toContain("data-file-path");
  });

  it("does NOT touch paths inside a fenced code block", async () => {
    const html = await renderMarkdown("```bash\ncat /etc/hosts.conf\n```");

    // A fence is a block token rendered from Shiki's markup — an anchor
    // spliced in there would break the highlighting, not just the layout.
    expect(html).not.toContain("data-file-path");
  });

  it("does not nest an anchor inside a link the author wrote", async () => {
    const html = await renderMarkdown("[the report](/repo/out/report.md)");

    // One anchor, not an anchor wrapping an anchor.
    expect(html.match(/<a /g)?.length).toBe(1);
    expect(html).toContain('data-file-path="/repo/out/report.md"');
  });

  it("does not mistake a URL path for a file path", async () => {
    const html = await renderMarkdown("fetched from https://example.com/static/app.js today");

    expect(html).not.toContain("data-file-path");
    expect(html).toContain('target="_blank"');
  });

  it("refuses an app route that looks like a file, rather than linking it", async () => {
    // `/api/x.json` would pass the path regex but `fileTargetFromHref` rejects
    // app routes — and a plain anchor here would NAVIGATE OUT of the chat.
    const html = await renderMarkdown("GET /api/sessions.json returns the list");

    expect(html).not.toContain("data-file-path");
    expect(html).not.toContain("<a ");
  });
});
