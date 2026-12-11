// ChatGPT-web-style message rendering: full markdown via markdown-it, code
// blocks syntax-highlighted with Shiki (VS Code grammars, dual light/dark
// theme), output XSS-sanitised with DOMPurify.
//
// Safety model (defence in depth):
//   1. markdown-it runs with `html: false`, so any raw HTML in the message text
//      is escaped — a message can never inject markup.
//   2. markdown-it's default `validateLink` already blocks javascript:/vbscript:
//      /data: URLs.
//   3. DOMPurify is a final belt-and-suspenders pass over the produced HTML.
// The Shiki-generated markup is our OWN trusted output; only the message text
// is untrusted, and (1)+(2) neutralise it before Shiki ever sees a code fence.

import MarkdownIt from "markdown-it";
import DOMPurify from "dompurify";
import { createHighlighterCore } from "shiki/core";
import { filesApi } from "@/api/files";

// Default color is the light theme (inline styles); the dark theme is emitted
// as `--shiki-dark*` CSS custom properties. `html.dark` CSS (see styles) flips
// to them, so highlighting follows the app's light/dark mode with no re-render.
const THEMES = { light: "github-light", dark: "github-dark" } as const;

// Per-language grammar loaders. Vite code-splits each into its own chunk; we
// import ONLY the ones a message actually uses (see ensureLangs), so opening a
// chat no longer eagerly downloads all ~23 grammars + the big ones (cpp ~780K).
// `default` typed loose (any) so the shiki module shape flows into
// createHighlighterCore / loadLanguage without a per-call cast.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const LANG_LOADERS: Record<string, () => Promise<{ default: any }>> = {
  javascript: () => import("shiki/langs/javascript.mjs"),
  typescript: () => import("shiki/langs/typescript.mjs"),
  tsx: () => import("shiki/langs/tsx.mjs"),
  jsx: () => import("shiki/langs/jsx.mjs"),
  python: () => import("shiki/langs/python.mjs"),
  bash: () => import("shiki/langs/bash.mjs"),
  json: () => import("shiki/langs/json.mjs"),
  yaml: () => import("shiki/langs/yaml.mjs"),
  toml: () => import("shiki/langs/toml.mjs"),
  markdown: () => import("shiki/langs/markdown.mjs"),
  html: () => import("shiki/langs/html.mjs"),
  css: () => import("shiki/langs/css.mjs"),
  vue: () => import("shiki/langs/vue.mjs"),
  sql: () => import("shiki/langs/sql.mjs"),
  go: () => import("shiki/langs/go.mjs"),
  rust: () => import("shiki/langs/rust.mjs"),
  java: () => import("shiki/langs/java.mjs"),
  c: () => import("shiki/langs/c.mjs"),
  cpp: () => import("shiki/langs/cpp.mjs"),
  diff: () => import("shiki/langs/diff.mjs"),
  docker: () => import("shiki/langs/docker.mjs"),
};

// Fence aliases → canonical loader key.
const ALIASES: Record<string, string> = {
  sh: "bash",
  shell: "bash",
  zsh: "bash",
  js: "javascript",
  ts: "typescript",
  py: "python",
  yml: "yaml",
  md: "markdown",
  rs: "rust",
  golang: "go",
  "c++": "cpp",
  cc: "cpp",
  h: "cpp",
  hpp: "cpp",
  dockerfile: "docker",
};

// Small high-frequency set loaded up front so the common path (bash/json/python
// /ts/js/diff) renders without a per-message grammar fetch. Everything else is
// pulled on demand the first time a message uses it.
const EAGER_LANGS = ["bash", "json", "python", "typescript", "javascript", "diff", "markdown"];

function canonical(lang: string): string {
  const l = lang.toLowerCase();
  return ALIASES[l] ?? l;
}

type HL = Awaited<ReturnType<typeof createHighlighterCore>>;
let hlPromise: Promise<HL> | null = null;
const inflight = new Map<string, Promise<void>>();

function ensureHighlighter(): Promise<HL> {
  if (!hlPromise) {
    hlPromise = (async () => {
      const { createOnigurumaEngine } = await import("shiki/engine/oniguruma");
      const [light, dark, ...eager] = await Promise.all([
        import("shiki/themes/github-light.mjs"),
        import("shiki/themes/github-dark.mjs"),
        ...EAGER_LANGS.map((l) => LANG_LOADERS[l]()),
      ]);
      return createHighlighterCore({
        themes: [light.default, dark.default],
        langs: eager.map((m) => m.default),
        engine: createOnigurumaEngine(import("shiki/wasm")),
      });
    })();
  }
  return hlPromise;
}

// Load (once) any not-yet-loaded grammars the given fence languages need.
async function ensureLangs(hl: HL, langs: Iterable<string>): Promise<void> {
  const loaded = new Set(hl.getLoadedLanguages());
  const jobs: Promise<void>[] = [];
  for (const raw of langs) {
    const lang = canonical(raw);
    if (loaded.has(lang) || !LANG_LOADERS[lang]) continue;
    let job = inflight.get(lang);
    if (!job) {
      job = LANG_LOADERS[lang]()
        .then((m) => hl.loadLanguage(m.default as never))
        .then(() => void inflight.delete(lang))
        .catch(() => void inflight.delete(lang));
      inflight.set(lang, job);
    }
    jobs.push(job);
  }
  if (jobs.length) await Promise.all(jobs);
}

// Scan fenced code blocks for their declared language, so we can preload just
// those grammars before rendering.
const FENCE_RE = /^[ \t]*(?:`{3,}|~{3,})[ \t]*([A-Za-z0-9_+-]+)/gm;
function scanFenceLangs(text: string): Set<string> {
  const out = new Set<string>();
  let m: RegExpExecArray | null;
  FENCE_RE.lastIndex = 0;
  while ((m = FENCE_RE.exec(text)) !== null) out.add(m[1]);
  return out;
}

type MD = InstanceType<typeof MarkdownIt>;
let md: MD | null = null;

// markdown-it's own `exports` map has no `./lib/*` entry, so `Token` and
// `StateCore` cannot be imported by path. Derive them from the rule signature
// instead — same types, no subpath import to break on the next minor.
type StateCore = Parameters<Parameters<MD["core"]["ruler"]["push"]>[1]>[0];
type Token = StateCore["tokens"][number];

function buildMd(hl: HL): MD {
  const instance = new MarkdownIt({
    html: false,
    linkify: true,
    breaks: true,
    highlight(code, lang): string {
      const language =
        lang && hl.getLoadedLanguages().includes(canonical(lang))
          ? canonical(lang)
          : "text";
      try {
        // Returning a full <pre> makes markdown-it skip its own wrapper.
        // Stamp the language onto the <pre> so the component can render a
        // header (label + copy button); `language` is from a fixed whitelist.
        const out = hl.codeToHtml(code, { lang: language, themes: THEMES });
        return out.replace("<pre ", `<pre data-lang="${language}" `);
      } catch {
        return ""; // fall back to markdown-it's escaped <pre><code>
      }
    },
  });
  installFilePathRule(instance);
  return instance;
}

// ---------------------------------------------------------------------------
// Bare file paths in prose
//
// A path is only tappable if it is an `<a>`: the DOMPurify hook below is what
// annotates anchors with `data-file-path`, and MessageBubble delegates clicks
// off that attribute. markdown-it's `linkify` covers URLs and emails only, so
// a path claude merely PRINTS —
//
//     • 完整文件路径：/srv/reports/.../index.html
//
// — stayed plain text with nothing to tap. This never showed on the desktop
// because the surface there is the xterm terminal, which regex-scans raw
// buffer lines (`frontend/src/composables/useXtermFileLinks.ts`); the phone
// has no terminal, it has this renderer, and the capability was simply absent
// rather than broken.
//
// The patterns are the terminal's, deliberately unchanged, including the
// left-boundary lookbehind that stops `csm/api/files.py` having its middle `/`
// read as the start of an absolute path, and the `(?!\/)` that keeps a `://`
// scheme body out. Keeping them identical means a path that is clickable in
// the terminal is clickable here, which is the only rule a user can hold.
const PATH_ALTERNATIVES = [
  // OSS objects use the same in-app preview as local files.
  /s3:\/\/[A-Za-z0-9._-]+\/(?:[A-Za-z0-9._\-/]*[A-Za-z0-9_\-/])?/,
  // Absolute, and `~/` which the backend expands.
  /(?<![A-Za-z0-9_.\-/~])(?:\/(?!\/)|~\/)[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,10}\b/,
  // Explicitly relative: ./x.py, ../x.py
  /(?<![A-Za-z0-9_.\-/~:])\.{1,2}\/[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,10}\b/,
  // Dotfile-rooted: .claude/skills/foo/SKILL.md
  /(?<![A-Za-z0-9_.\-/~:])\.[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,10}\b/,
  // Bare relative: backend/csm/api/files.py. First segment forbids `.` so
  // `example.com/foo.html` cannot start at `example`.
  /(?<![A-Za-z0-9_.\-/~:])[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,10}\b/,
];
// A trailing `:line[:col]` is swept into the match so it reaches
// `fileTargetFromHref`, which splits it off and scrolls the preview there.
const FILE_PATH_RE = new RegExp(
  `(?:${PATH_ALTERNATIVES.map((re) => `(?:${re.source})`).join("|")})(?::\\d+(?::\\d+)?)?`,
  "g",
);

function textToken(state: StateCore, content: string, level: number): Token {
  const token = new state.Token("text", "", 0);
  token.content = content;
  token.level = level;
  return token;
}

/** Wrap `inner` in an anchor pointing at `href`. */
function anchored(
  state: StateCore,
  href: string,
  level: number,
  inner: Token[],
): Token[] {
  const open = new state.Token("link_open", "a", 1);
  open.attrSet("href", ossPath(href) ? filesApi.previewUrl(href) : href);
  open.level = level;
  const close = new state.Token("link_close", "a", -1);
  close.level = level;
  // NB: this bypasses markdown-it's `validateLink`, which only runs in the
  // `link` inline rule. Safe here and only here, because the href is not user
  // text — it is a slice matched by the patterns above, which admit nothing
  // outside `[A-Za-z0-9_.\-/~:]` and so cannot carry a scheme.
  return [open, ...inner, close];
}

/** Split a text token around every path it contains. Null when it has none. */
function linkifyText(state: StateCore, token: Token): Token[] | null {
  const text = token.content;
  const out: Token[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  FILE_PATH_RE.lastIndex = 0;
  while ((match = FILE_PATH_RE.exec(text)) !== null) {
    // Only link what the click handler can actually open. Without this an
    // app route that happens to look like a file (`/api/x.json`) would become
    // an ordinary anchor and a tap would NAVIGATE OUT of the chat — worse
    // than the inert text it replaced.
    if (!fileTargetFromHref(match[0])) continue;
    if (match.index > last) {
      out.push(textToken(state, text.slice(last, match.index), token.level));
    }
    out.push(
      ...anchored(state, match[0], token.level, [
        textToken(state, match[0], token.level + 1),
      ]),
    );
    last = match.index + match[0].length;
  }
  if (!out.length) return null;
  if (last < text.length) {
    out.push(textToken(state, text.slice(last), token.level));
  }
  return out;
}

/**
 * Wrap an inline-code span in an anchor — but only when the span is a path and
 * nothing else. Claude writes paths as `` `backend/csm/api/files.py` `` at
 * least as often as bare, so leaving code spans alone would miss most of them;
 * splitting INSIDE one would be wrong, because a code span is a single opaque
 * run and a fragment of it is not a file.
 */
function linkifyCode(state: StateCore, token: Token): Token[] | null {
  const content = token.content.trim();
  FILE_PATH_RE.lastIndex = 0;
  const match = FILE_PATH_RE.exec(content);
  if (!match || match.index !== 0 || match[0].length !== content.length) return null;
  if (!fileTargetFromHref(content)) return null;
  return anchored(state, content, token.level, [token]);
}

function installFilePathRule(instance: MD): void {
  // Pushed, so it runs after `linkify` and after `text_join` has merged
  // adjacent text tokens — scanning half a run would miss paths that straddle
  // the seam. Only `inline` tokens are visited, which is what keeps fenced
  // code out of reach: a fence is its own block token and its body is Shiki's
  // markup, not children.
  instance.core.ruler.push("csm_file_paths", (state) => {
    for (const block of state.tokens) {
      if (block.type !== "inline" || !block.children) continue;
      const children = block.children;
      const out: Token[] = [];
      let linkDepth = 0;
      let changed = false;
      for (const child of children) {
        if (child.type === "link_open") {
          linkDepth++;
          const href = child.attrGet("href");
          if (typeof href === "string" && ossPath(href)) child.attrSet("href", filesApi.previewUrl(href));
        }
        else if (child.type === "link_close") linkDepth--;
        // Never nest an anchor inside one the author already wrote.
        const eligible =
          linkDepth === 0 && (child.type === "text" || child.type === "code_inline");
        const replacement = !eligible
          ? null
          : child.type === "text"
            ? linkifyText(state, child)
            : linkifyCode(state, child);
        if (!replacement) {
          out.push(child);
          continue;
        }
        changed = true;
        out.push(...replacement);
      }
      if (changed) block.children = out;
    }
  });
}

let hookInstalled = false;

function ossPath(href: string): boolean {
  return /^s3:\/\/[A-Za-z0-9._-]+\/[A-Za-z0-9._\-/]*$/.test(href)
    && !href.slice("s3://".length).split("/").some((part) => part === "." || part === "..");
}

export interface FileLinkTarget {
  path: string;
  line: number | null;
}

const APP_ROUTE_RE = /^\/(?:api|m|s|notifications)(?:\/|$)/;
const FILE_NAME_RE = /(?:^|\/)(?:README|LICENSE|Makefile|Dockerfile|AGENTS\.md)$/i;

/** Turn a markdown href into a local preview target when it clearly names a
 * file. Web/app links stay ordinary links; absolute, ./, ../ and file-like
 * relative paths become in-app previews. A trailing `:line[:column]` or
 * `#Lline` is display metadata and is removed before calling the backend. */
export function fileTargetFromHref(href: string): FileLinkTarget | null {
  let value = (href || "").trim();
  if (!value || value.startsWith("#")) return null;
  const ossPrefix = "/api/files/oss/view/";
  if (value.startsWith(ossPrefix)) value = "s3://" + value.slice(ossPrefix.length);
  if (ossPath(value)) return { path: value, line: null };

  // Parse this while the query is still encoded. Decoding the entire href
  // first would turn an encoded `&` in a valid filename into a query separator.
  if (value.startsWith("/api/files/preview?")) {
    const query = value.slice(value.indexOf("?") + 1).split("#", 1)[0];
    const path = new URLSearchParams(query).get("path");
    return path ? fileTargetFromHref(path) : null;
  }

  try {
    value = decodeURIComponent(value);
  } catch {
    // A malformed escape is not a safe preview target. Leave it to the normal
    // browser link behaviour rather than guessing a filesystem path.
    return null;
  }

  if (/^file:\/\//i.test(value)) {
    try {
      value = new URL(value).pathname;
    } catch {
      return null;
    }
  } else if (/^[a-z][a-z0-9+.-]*:/i.test(value)) {
    return null;
  }

  let line: number | null = null;
  const hashLine = value.match(/#L(\d+)(?:C\d+)?$/i);
  if (hashLine) {
    line = Number(hashLine[1]);
    value = value.slice(0, -hashLine[0].length);
  } else {
    value = value.split("#", 1)[0];
  }
  value = value.split("?", 1)[0];

  const suffix = value.match(/:(\d+)(?::\d+)?$/);
  if (suffix) {
    line = Number(suffix[1]);
    value = value.slice(0, -suffix[0].length);
  }

  if (!value || APP_ROUTE_RE.test(value)) return null;
  const isExplicitPath = /^(?:\/|\.\.?\/|~\/)/.test(value);
  const isFileLikeRelative =
    !value.startsWith("/") &&
    (FILE_NAME_RE.test(value) || /(?:^|\/)[^/]+\.[A-Za-z0-9][A-Za-z0-9._-]*$/.test(value));
  if (!isExplicitPath && !isFileLikeRelative) return null;

  return { path: value, line };
}

function installLinkHook() {
  if (hookInstalled) return;
  hookInstalled = true;
  // External links open in a new tab. Local file links are annotated for the
  // delegated click handler in MessageBubble and stay inside the app.
  DOMPurify.addHook("afterSanitizeAttributes", (node) => {
    if (node.tagName === "A") {
      const target = fileTargetFromHref(node.getAttribute("href") || "");
      if (target) {
        node.setAttribute("data-file-path", target.path);
        if (target.line) node.setAttribute("data-file-line", String(target.line));
        node.removeAttribute("target");
        node.removeAttribute("rel");
        return;
      }
      node.setAttribute("target", "_blank");
      node.setAttribute("rel", "noopener noreferrer");
    }
  });
}

/**
 * Render assistant message markdown to sanitised HTML. Async because Shiki's
 * highlighter (WASM + grammars) loads lazily, and this message's specific
 * languages are pulled on demand before rendering.
 */
export async function renderMarkdown(text: string): Promise<string> {
  installLinkHook();
  const hl = await ensureHighlighter();
  await ensureLangs(hl, scanFenceLangs(text ?? ""));
  if (!md) md = buildMd(hl);
  const raw = md.render(text ?? "");
  // Keep Shiki's inline styles + CSS custom props (--shiki-dark*) intact.
  return DOMPurify.sanitize(raw, {
    ADD_ATTR: ["style", "class", "data-file-path", "data-file-line"],
  });
}

/** Warm the highlighter ahead of first render (e.g. on chat mount). */
export function preloadHighlighter(): void {
  void ensureHighlighter();
}
