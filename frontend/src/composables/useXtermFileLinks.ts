import type { IBufferLine, IDisposable, Terminal } from '@xterm/xterm'
import { filesApi } from '../api/files'
import { isOssConfigured, S3_URI_RE } from '../lib/ossLink'

/**
 * Register clickable-link providers on an xterm.js Terminal for
 * (a) absolute file paths + ~/ prefixed paths, and (b) s3:// URIs.
 * Both open in a fresh browser tab so the running session stays put.
 *
 * Returns an IDisposable-like object; caller must invoke .dispose()
 * before tearing the terminal down to unregister the providers.
 *
 * Regex notes:
 *   Absolute path: `/` followed by 1+ path chars ending in a `.ext` of
 *   1..10 chars. Requires an extension so we don't over-match plain
 *   `/usr/bin` style non-file tokens.
 *
 *   ~/ path: same shape but rooted at `~/`. Server-side expands `~`
 *   via os.path.expanduser using uvicorn's HOME.
 *
 *   s3://: shared with the chat renderer — see `lib/ossLink.ts`, which
 *   owns the pattern so a URI resolves the same way from either surface.
 *
 * All three matchers deliberately stop at whitespace / typical shell
 * delimiters so surrounding punctuation in claude's prose doesn't get
 * swept into the URL.
 */
// Left-boundary lookbehind so `/` inside a printed relative path like
// `backend/csm/api/files.py` doesn't get grabbed as the start of an
// absolute path.
//
// URL schemes (`https://x/foo.png`, `s3://…`) are excluded via the
// `(?!\/)` lookahead on the leading slash — a scheme's body always starts
// with a DOUBLE slash (`://`), so rejecting a `/` immediately followed by
// another `/` drops `//x/foo.png` without needing to blacklist `:` in the
// lookbehind. Blacklisting `:` was too broad: it also killed legit
// absolute paths glued to a prose label with no space, e.g.
// `new APK:/data/.../pgf.apk` — the `:` before `/data` made the whole path
// unclickable. Single-slash label prefixes now resolve; `://` schemes don't.
const FILE_ABS_RE = /(?<![A-Za-z0-9_.\-/~])(?:\/(?!\/)|~\/)[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,10}\b/g
// Relative-path matcher: requires an explicit `./` prefix.
const FILE_REL_RE = /\.\/[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,10}\b/g
// Bare relative paths like `backend/csm/api/files.py:32` printed in
// prose. Requires ≥1 `/` and a real .ext. First segment forbids `.` so
// `example.com/foo.bar` won't start at `example`. `:` excluded from the
// lookbehind so URL bodies (`https://host/x.py`) don't have `host/x.py`
// grabbed as a bare relative path either.
const FILE_BARE_REL_RE = /(?<![A-Za-z0-9_.\-/~:])[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,10}\b/g
// Dotfile-rooted relative paths like `.claude/skills/foo/SKILL.md`. The
// bare-rel matcher can't handle these because its first segment is
// `[A-Za-z0-9_\-]+` (no `.`) and the lookbehind also excludes `.`, so a
// leading dot is rejected on both ends. This matcher anchors on `.` +
// wordchars + `/…ext` and stays sid-gated for cwd anchoring.
const FILE_DOT_REL_RE = /(?<![A-Za-z0-9_.\-/~:])\.[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,10}\b/g
// Plain http(s) URLs printed in the terminal (e.g. a rendered OSS report link
// `https://oss.example.com/bucket/key.html`, or any web link a tool emits).
// These have no matcher otherwise, so they render as dead text. Opened
// directly in a new tab — they're already absolute, no backend redirect. The
// trailing char class forces the match to END on a URL-ish char so sentence
// punctuation glued to the link (`…report.html.` / `(…/a)`) isn't swallowed.
const HTTP_URL_RE = /https?:\/\/[A-Za-z0-9._~:/?#@!$&*+;=%\-]+[A-Za-z0-9/#=]/g

interface AnyLinkProvider {
  provideLinks(
    line: number,
    callback: (links: unknown[] | undefined) => void,
  ): void
}

// xterm.js typedefs don't expose the link provider surface cleanly
// enough for TS strict mode; the runtime shape is stable, so cast
// through `any` at the registration boundary.
export function attachXtermFileLinks(term: Terminal, sid?: string | null): IDisposable {
  const disposables: IDisposable[] = []
  disposables.push(registerMatcher(term, FILE_ABS_RE, (match) => {
    window.open(filesApi.previewUrl(match, sid), '_blank', 'noopener,noreferrer')
  }))
  if (sid) {
    disposables.push(registerMatcher(term, FILE_REL_RE, (match) => {
      window.open(filesApi.previewUrl(match, sid), '_blank', 'noopener,noreferrer')
    }))
    disposables.push(registerMatcher(term, FILE_BARE_REL_RE, (match) => {
      window.open(filesApi.previewUrl(match, sid), '_blank', 'noopener,noreferrer')
    }))
    disposables.push(registerMatcher(term, FILE_DOT_REL_RE, (match) => {
      window.open(filesApi.previewUrl(match, sid), '_blank', 'noopener,noreferrer')
    }))
  }
  // Only when the server actually has an OSS host — otherwise the redirect
  // endpoint 503s and the underline in the terminal is a lie.
  //
  // The gate is checked PER HOVER, not here. It used to wrap this `push`, and
  // that made a boolean read at one instant decide a terminal's behaviour for
  // its whole life: `main.ts` fires `/api/version` unawaited after mount, so a
  // terminal attached before the answer landed — or on a page load where that
  // one request was among the ones the SSH tunnel silently drops (see the
  // keep-alive note in CLAUDE.md) — carried no s3 matcher at all, with a full
  // page reload as the only cure. Reading it inside `provideLinks` costs one
  // boolean per hovered row and self-heals the moment the gate opens.
  disposables.push(registerMatcher(term, S3_URI_RE, (match) => {
    window.open(filesApi.ossRedirectUrl(match), '_blank', 'noopener,noreferrer')
  }, isOssConfigured))
  // Plain http(s) links — open the absolute URL directly.
  disposables.push(registerMatcher(term, HTTP_URL_RE, (match) => {
    window.open(match, '_blank', 'noopener,noreferrer')
  }))
  return {
    dispose() {
      for (const d of disposables) {
        try { d.dispose() } catch (_) { /* ignore */ }
      }
    },
  }
}

/**
 * Read a buffer line as its text PLUS a code-unit → cell-column map.
 *
 * `translateToString()` on its own is not enough to build an `ILink.range`:
 * the string is indexed in JS code units while a range is measured in CELLS,
 * and one CJK glyph is a single code unit occupying TWO cells. Codex narrates
 * in Chinese around the paths it prints (`• 收到目标路径。…到 s3://…/temp/`),
 * so a range built from `match.index` landed up to a dozen columns LEFT of the
 * text it was meant to underline: hovering the URI did nothing, and hovering
 * the prose beside it lit up the link. Claude's ASCII-only tool output hid
 * this — there the two indexes happen to coincide.
 *
 * Widths come from the buffer's own cells rather than a local wcwidth table on
 * purpose: those cells ARE what the renderer laid out, so they cannot disagree
 * with what the user is pointing at. A wide glyph's trailing cell reports
 * width 0 and starts no new character; a combining mark rides in its base
 * char's cell, which is why one cell can contribute several code units.
 *
 * Deliberately NOT cached across calls: codex repaints a row in place many
 * times a second, so a map keyed by row number would go stale immediately and
 * hand back ranges for text that is no longer there.
 */
function readLine(line: IBufferLine): { text: string; cols: number[] } {
  let text = ''
  // cols[i] = 1-based cell column of text[i], with one extra entry past the
  // end so a match's last column is `cols[matchEnd] - 1` even when the match
  // runs to the edge of the line.
  const cols: number[] = []
  const scratch = line.getCell(0)
  for (let x = 0; x < line.length; x++) {
    const cell = line.getCell(x, scratch)
    if (!cell || cell.getWidth() === 0) continue
    const chars = cell.getChars() || ' '
    for (let k = 0; k < chars.length; k++) cols.push(x + 1)
    text += chars
  }
  cols.push(line.length + 1)
  // Match `translateToString(true)`, which trims the right edge — otherwise
  // every matcher would scan the full-width run of blanks codex leaves behind.
  let end = text.length
  while (end > 0 && text.charCodeAt(end - 1) === 32) end--
  return { text: text.slice(0, end), cols }
}

function registerMatcher(
  term: Terminal,
  re: RegExp,
  onClick: (match: string) => void,
  enabled?: () => boolean,
): IDisposable {
  const provider: AnyLinkProvider = {
    provideLinks(y, callback) {
      if (enabled && !enabled()) { callback(undefined); return }
      const line = term.buffer.active.getLine(y - 1)
      if (!line) { callback(undefined); return }
      const { text, cols } = readLine(line)
      // Fresh regex per call — global flag carries `lastIndex` state.
      const localRe = new RegExp(re.source, re.flags)
      const links: unknown[] = []
      let m: RegExpExecArray | null
      while ((m = localRe.exec(text)) !== null) {
        const startCol = cols[m.index]              // xterm ranges are 1-indexed
        const endCol = cols[m.index + m[0].length] - 1
        if (startCol === undefined || !(endCol >= startCol)) continue
        links.push({
          range: {
            start: { x: startCol, y },
            end: { x: endCol, y },
          },
          text: m[0],
          activate: (_ev: MouseEvent, uri: string) => onClick(uri),
          hover: undefined,
          leave: undefined,
        })
      }
      callback(links.length ? links : undefined)
    },
  }
  return (term as unknown as { registerLinkProvider(p: AnyLinkProvider): IDisposable })
    .registerLinkProvider(provider)
}
