import type { IBufferLine, IDisposable, Terminal } from '@xterm/xterm'
import { filesApi } from '../api/files'
import { isOssLinkable, ossHttpHref, ossOpenUrl, S3_URI_RE } from '../lib/ossLink'

/**
 * THE click choke point for every terminal link surface: the regex matchers
 * above AND OSC-8 hyperlinks (CLIs like codex emit `\x1b]8;;URL` — xterm
 * renders and clicks those natively, bypassing any link provider; terminals
 * intercept them via the `linkHandler` option, see useTerminalManager).
 *
 * Routes OSS links of both spellings (`s3://…` and the OSS host's http(s)
 * URLs) through the inline reader while it is healthy — read at click time —
 * and opens everything else directly.
 */
export function openTerminalUrl(url: string): void {
  const target = url.startsWith('s3://') ? ossOpenUrl(url) : ossHttpHref(url)
  window.open(target, '_blank', 'noopener,noreferrer')
}

/**
 * Register clickable-link providers on an xterm.js Terminal for
 * (a) absolute file paths + ~/ prefixed paths, and (b) s3:// and http(s) URLs.
 * Both open in a fresh browser tab so the running session stays put.
 *
 * URL/URI matchers additionally STITCH SOFT-WRAPPED links back together: a
 * long OSS report link (>100 chars) is cut by the TUI at the terminal's right
 * edge and printed, indented, on the following row(s) — no single buffer row
 * holds the full URL, so a per-row regex can never match it and the link
 * renders as dead text. Continuation rows are recognised by running into the
 * last cell of their row (only an edge-terminated run was cut mid-token) and
 * appended into one link whose range spans the rows; xterm hit-tests ranges
 * linearised as y*cols+x, so multi-row ranges hover and click natively.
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

// A single char that may legally appear INSIDE a URL/URI body (the body class
// of HTTP_URL_RE; the s3 key class is a subset). Used only to recognise
// soft-wrapped continuations — the TUI cuts a long URL exactly at the right
// edge and prints the rest, indented, on the following row.
const URL_BODY_CHAR = /[A-Za-z0-9._~:/?#@!$&*+;=%\-]/
// How many rows a single URL/URI may be wrapped across. A 122-char OSS report
// link in a fenced block (~76 usable cols) takes 2 rows; 3 leaves headroom
// without ever stitching a whole paragraph by accident.
const MAX_WRAP_ROWS = 3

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
  // Order matters: xterm's Linkifier hands the hover to the FIRST registered
  // provider that returns a link containing the pointer. s3/http register
  // before the file matchers on purpose — a wrapped URL's continuation row
  // (`…html`) looks exactly like a bare relative path, and the stitched
  // full-URL link must win over that path fragment.
  // Only when the click can actually land somewhere — an OSS host configured,
  // or the inline reader healthy — otherwise the redirect endpoint 503s and
  // the underline in the terminal is a lie. `ossOpenUrl` (not the raw
  // redirect) is read at CLICK time, so a reader started or stopped mid-chat
  // flips existing terminal links without reattaching.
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
    openTerminalUrl(match)
  }, isOssLinkable, true))
  // Plain http(s) links — OSS-host URLs detour through the inline reader
  // while it is healthy (read at CLICK time, same as the s3 matcher above);
  // every other web link opens directly, as before.
  disposables.push(registerMatcher(term, HTTP_URL_RE, (match) => {
    openTerminalUrl(match)
  }, undefined, true))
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
function readLine(line: IBufferLine): { text: string; cols: number[]; width: number } {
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
  return { text: text.slice(0, end), cols, width: line.length }
}

/** True iff `endIdx` (exclusive, in code units) lands on the row's LAST cell —
 * i.e. the text ran into the right edge instead of stopping short of it. Only
 * an edge-terminated run can have been cut mid-token by a soft wrap, so this
 * is what separates "the URL continues next row" from "the URL ended here and
 * the next row just happens to start with URL-ish chars". */
function runsToEdge(read: { cols: number[]; width: number }, endIdx: number): boolean {
  return read.cols[endIdx] === read.width + 1
}

/** Exclusive end of the URL-body run starting exactly at `i`, or `i` itself
 * when the char at `i` cannot continue a URL. */
function urlRunEnd(s: string, i: number): number {
  let j = i
  while (j < s.length && URL_BODY_CHAR.test(s[j])) j++
  return j
}

/** Start index of the URL-body run that ends the string, or -1 when the
 * string's last char is not URL-body (an anchor candidate must end in one). */
function trailingUrlRunStart(s: string): number {
  let j = s.length
  while (j > 0 && URL_BODY_CHAR.test(s[j - 1])) j--
  return j === s.length ? -1 : j
}

/** Append the continuation rows below `anchorY` to `base`, while each row
 * starts (after its indent) with a URL-body run and the run so far was cut at
 * the right edge. Returns the stitched text plus where it ends. */
function stitchForward(
  term: Terminal,
  anchorY: number,
  base: string,
): { text: string; endY: number; endX: number } | null {
  const buffer = term.buffer.active
  let text = ''
  let endY = anchorY
  let endX = -1
  for (let k = 1; k <= MAX_WRAP_ROWS; k++) {
    const line = buffer.getLine(anchorY - 1 + k)
    if (!line) break
    const read = readLine(line)
    if (!read.text) break
    const lead = read.text.length - read.text.trimStart().length
    const runEnd = urlRunEnd(read.text, lead)
    if (runEnd === lead) break // first non-space char can't continue a URL
    text += read.text.slice(lead, runEnd)
    endY = anchorY + k
    endX = read.cols[runEnd - 1]
    // Run stopped short of the right edge → the URL ends on this row.
    if (!runsToEdge(read, runEnd)) break
  }
  if (!text) return null
  return { text: base + text, endY, endX }
}

/** When row `y` itself is a wrapped URL's continuation, rebuild the whole URL
 * by walking up to the scheme-bearing anchor row and stitching forward again,
 * so hovering (and clicking) the tail opens the full link too. */
function wrappedLinkAt(
  term: Terminal,
  y: number,
  re: RegExp,
): { text: string; range: { start: { x: number; y: number }; end: { x: number; y: number } } } | null {
  const buffer = term.buffer.active
  const line = buffer.getLine(y - 1)
  if (!line) return null
  const read = readLine(line)
  if (!read.text) return null
  const lead = read.text.length - read.text.trimStart().length
  if (urlRunEnd(read.text, lead) === lead) return null // row starts with non-URL prose
  for (let k = 1; k <= MAX_WRAP_ROWS; k++) {
    const prev = buffer.getLine(y - 1 - k)
    if (!prev) return null
    const prevRead = readLine(prev)
    if (!prevRead.text || trailingUrlRunStart(prevRead.text) === -1) return null
    if (!runsToEdge(prevRead, prevRead.text.length)) return null // ended short → not cut
    // A middle segment has no scheme, so the base regex stays silent on it;
    // the row whose match runs to the edge is the one holding the scheme.
    const m = new RegExp(re.source, re.flags).exec(prevRead.text)
    if (m && m.index + m[0].length === prevRead.text.length) {
      const stitched = stitchForward(term, y - k, m[0])
      if (!stitched || stitched.endY < y) return null
      return {
        text: stitched.text,
        range: {
          start: { x: prevRead.cols[m.index], y: y - k },
          end: { x: stitched.endX, y: stitched.endY },
        },
      }
    }
    // Else it was itself a middle segment — keep walking up.
  }
  return null
}

function registerMatcher(
  term: Terminal,
  re: RegExp,
  onClick: (match: string) => void,
  enabled?: () => boolean,
  stitch?: boolean,
): IDisposable {
  const provider: AnyLinkProvider = {
    provideLinks(y, callback) {
      if (enabled && !enabled()) { callback(undefined); return }
      const line = term.buffer.active.getLine(y - 1)
      if (!line) { callback(undefined); return }
      const { text, cols, width } = readLine(line)
      // Fresh regex per call — global flag carries `lastIndex` state.
      const localRe = new RegExp(re.source, re.flags)
      const links: unknown[] = []
      if (stitch) {
        const wrapped = wrappedLinkAt(term, y, re)
        if (wrapped) {
          links.push({
            range: wrapped.range,
            text: wrapped.text,
            activate: (_ev: MouseEvent, uri: string) => onClick(uri),
            hover: undefined,
            leave: undefined,
          })
        }
      }
      let m: RegExpExecArray | null
      while ((m = localRe.exec(text)) !== null) {
        const startCol = cols[m.index]              // xterm ranges are 1-indexed
        const endIdx = m.index + m[0].length
        let linkText = m[0]
        let endX = cols[endIdx] - 1
        let endY = y
        // A match cut at the right edge continues on the next row(s) — stitch
        // the pieces back into one clickable link spanning them.
        if (stitch && endIdx === text.length && runsToEdge({ cols, width }, endIdx)) {
          const ext = stitchForward(term, y, linkText)
          if (ext) { linkText = ext.text; endX = ext.endX; endY = ext.endY }
        }
        if (startCol === undefined || endX < 1 || (endY === y && endX < startCol)) continue
        links.push({
          range: {
            start: { x: startCol, y },
            end: { x: endX, y: endY },
          },
          text: linkText,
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
