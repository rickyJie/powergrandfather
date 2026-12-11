import { afterEach, beforeEach, describe, expect, it } from 'vitest'

// Imported, not re-declared: this one is exported by the module that owns it
// (`lib/ossLink.ts`), shared with the markdown renderer, so a copy here could
// drift from the pattern actually shipped — which is how the file matchers
// below are still written, and why they carry the sync warning.
import { S3_URI_RE, setOssConfigured } from '../lib/ossLink'
import { attachXtermFileLinks } from './useXtermFileLinks'

// Re-declare the regexes here for test isolation (mirrors source-of-truth
// in useXtermFileLinks.ts — keep in sync if that file changes).
const FILE_ABS_RE = /(?<![A-Za-z0-9_.\-/~])(?:\/(?!\/)|~\/)[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,10}\b/g
const FILE_BARE_REL_RE = /(?<![A-Za-z0-9_.\-/~:])[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,10}\b/g
const FILE_DOT_REL_RE = /(?<![A-Za-z0-9_.\-/~:])\.[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,10}\b/g
const HTTP_URL_RE = /https?:\/\/[A-Za-z0-9._~:/?#@!$&*+;=%\-]+[A-Za-z0-9/#=]/g

function matches(re: RegExp, text: string): string[] {
  const local = new RegExp(re.source, re.flags)
  const out: string[] = []
  let m: RegExpExecArray | null
  while ((m = local.exec(text)) !== null) out.push(m[0])
  return out
}

describe('FILE_ABS_RE', () => {
  it('matches a plain absolute path with extension', () => {
    expect(matches(FILE_ABS_RE, 'see /etc/hosts.txt for details')).toEqual(['/etc/hosts.txt'])
  })

  it('matches ~/ prefixed path', () => {
    expect(matches(FILE_ABS_RE, 'cat ~/.zshrc.local end')).toEqual(['~/.zshrc.local'])
  })

  it('does NOT match inside a relative prose path', () => {
    // The `/csm/api/files.py` fragment should not be snapped up.
    expect(matches(FILE_ABS_RE, 'backend/csm/api/files.py')).toEqual([])
  })

  it('does NOT match inside an http(s):// URL', () => {
    // Regression for the wandb URL bug — `://wandb.ai/foo.png` used to
    // be grabbed as `//wandb.ai/foo.png` (an "absolute path") and sent
    // to preview, which 404'd or hit the wrong redirect path. Still
    // rejected after the `:`-lookbehind → `(?!\/)`-lookahead swap because
    // scheme bodies always begin with a double slash.
    expect(matches(FILE_ABS_RE, 'open https://wandb.ai/foo/img.png here')).toEqual([])
    expect(matches(FILE_ABS_RE, 'http://example.com/x.py')).toEqual([])
  })

  it('matches an absolute path glued to a prose label by a colon', () => {
    // Regression: `新 APK:/data/.../pgf.apk` — the `:` immediately before
    // `/data` (no space) used to fail the lookbehind and make the whole
    // path unclickable. A single-slash label prefix must still resolve.
    expect(
      matches(FILE_ABS_RE, '新 APK:/home/dev/app/pgf-connector-v0.3.3-debug.apk'),
    ).toEqual(['/home/dev/app/pgf-connector-v0.3.3-debug.apk'])
  })
})

describe('FILE_BARE_REL_RE', () => {
  it('matches a bare relative path', () => {
    expect(matches(FILE_BARE_REL_RE, 'edit backend/csm/api/files.py:32')).toEqual([
      'backend/csm/api/files.py',
    ])
  })

  it('does NOT match example.com/foo.html', () => {
    // First-segment forbids `.` so `example` -> can't reach `.com/foo.html`
    // via lookbehind rejection either.
    expect(matches(FILE_BARE_REL_RE, 'see example.com/foo.html')).toEqual([])
  })

  it('does NOT match inside https:// URL body', () => {
    // With `:` in the lookbehind, `host/path.py` in `https://host/path.py`
    // is rejected because the `h` in `host` is preceded by `/` (already
    // in the class) — but the stricter guard is against `.png` tails.
    expect(matches(FILE_BARE_REL_RE, 'go to https://host/path.py now')).toEqual([])
  })
})

describe('FILE_DOT_REL_RE', () => {
  it('matches .claude/skills/foo/SKILL.md', () => {
    expect(matches(FILE_DOT_REL_RE, 'open .claude/skills/pre-merge-check/SKILL.md now')).toEqual([
      '.claude/skills/pre-merge-check/SKILL.md',
    ])
  })

  it('matches .github/workflows/ci.yml', () => {
    expect(matches(FILE_DOT_REL_RE, 'edit .github/workflows/ci.yml')).toEqual([
      '.github/workflows/ci.yml',
    ])
  })

  it('does NOT match .env alone (no subpath)', () => {
    // Dot-rooted matcher requires ≥1 `/` between root and ext, so top
    // level dotfiles like `.env` don't match — that's intentional; those
    // aren't previewable anyway.
    expect(matches(FILE_DOT_REL_RE, 'check .env for secrets')).toEqual([])
  })

  it('does NOT match ./foo.py (that is FILE_REL_RE territory)', () => {
    // `.` then `/` — no wordchar between — so FILE_DOT_REL_RE won't
    // start (first segment needs at least one wordchar after `.`).
    expect(matches(FILE_DOT_REL_RE, './foo.py')).toEqual([])
  })
})

describe('HTTP_URL_RE', () => {
  it('matches a full OSS report https URL', () => {
    // Regression: a rendered OSS report link was dead text because no
    // matcher covered plain http(s):// URLs (only s3:// + file paths).
    const url =
      'https://oss.example.com/example-bucket/sample_pipeline/reports/report_validity_2026-08-23.html'
    expect(matches(HTTP_URL_RE, `see ${url} for results`)).toEqual([url])
  })

  it('drops sentence punctuation glued to the link', () => {
    expect(matches(HTTP_URL_RE, '打开 https://x.com/a.html.')).toEqual(['https://x.com/a.html'])
    expect(matches(HTTP_URL_RE, '见 (https://x.com/path/a) 里')).toEqual(['https://x.com/path/a'])
  })

  it('keeps port / query / fragment', () => {
    expect(matches(HTTP_URL_RE, 'http://host:8000/x?b=1&c=2#frag next')).toEqual([
      'http://host:8000/x?b=1&c=2#frag',
    ])
  })

  it('does NOT match s3:// (that is S3_RE territory)', () => {
    expect(matches(HTTP_URL_RE, 's3://bucket/key.html')).toEqual([])
  })
})

describe('S3_URI_RE (shared with the chat renderer)', () => {
  it('stops before sentence punctuation glued to the URI', () => {
    // The terminal used to carry its own `/s3:\/\/[A-Za-z0-9_.\-/]+/`, which
    // ended in a plain `+` and swallowed a trailing period. The backend
    // allowlist accepts `.` in a key, so it 302'd happily to a URL that 404s on
    // OSS — a failure visible only at the last hop.
    expect(matches(S3_URI_RE, 'see s3://b/k.html.')).toEqual(['s3://b/k.html'])
    expect(matches(S3_URI_RE, '报告 s3://b/k.html。')).toEqual(['s3://b/k.html'])
    expect(matches(S3_URI_RE, '(s3://b/k.html)')).toEqual(['s3://b/k.html'])
  })

  it('matches the real report URI whole', () => {
    const uri = 's3://example-bucket/sample_pipeline/reports/report_scene_2026-08-27.html'
    expect(matches(S3_URI_RE, `产物在 ${uri} 里`)).toEqual([uri])
  })

  it('ignores a scheme with no key', () => {
    expect(matches(S3_URI_RE, '裸 s3:// 没内容')).toEqual([])
  })

  it('stops at a query string the backend would reject anyway', () => {
    expect(matches(S3_URI_RE, 's3://b/k.html?sig=x')).toEqual(['s3://b/k.html'])
  })
})

// ---------------------------------------------------------------------------
// Harness for the provider side of the composable.
//
// These build a real-ish buffer line — a CELL ARRAY, not just a string —
// because the whole point of the range tests below is that cells and code
// units disagree. Which glyphs are double-width is TEST DATA here on purpose:
// production reads the widths off the buffer instead of deciding them, so a
// width table living in both places could never drift them apart.
// ---------------------------------------------------------------------------
const WIDE_RE = /[ᄀ-ᅟ⺀-〾ぁ-㏿㐀-䶿一-鿿ꀀ-꓏가-힣豈-﫿︰-﹯＀-｠￠-￦]/

function fakeLine(text: string, cols = 200) {
  const cells: { chars: string; width: number }[] = []
  for (const ch of text) {
    const wide = WIDE_RE.test(ch)
    cells.push({ chars: ch, width: wide ? 2 : 1 })
    if (wide) cells.push({ chars: '', width: 0 })  // trailing half of the glyph
  }
  while (cells.length < cols) cells.push({ chars: '', width: 1 })
  return {
    length: cells.length,
    getCell: (x: number) => {
      const c = cells[x]
      return c ? { getChars: () => c.chars, getWidth: () => c.width } : undefined
    },
  }
}

interface FoundLink { text: string; start: number; end: number; startY: number; endY: number }

function fakeTerm(lines: string[]) {
  const providers: { provideLinks(y: number, cb: (l: unknown[] | undefined) => void): void }[] = []
  const term = {
    registerLinkProvider: (p: never) => {
      providers.push(p)
      return { dispose() {} }
    },
    buffer: {
      active: {
        getLine: (i: number) => (lines[i] === undefined ? null : fakeLine(lines[i])),
      },
    },
  }
  // Every provider is asked for the row, exactly as xterm's Linkifier does.
  const linksOn = (y: number): FoundLink[] => {
    const out: FoundLink[] = []
    for (const p of providers) {
      p.provideLinks(y, (links) => {
        for (const l of (links ?? []) as { text: string; range: { start: { x: number; y: number }, end: { x: number; y: number } } }[]) {
          out.push({ text: l.text, start: l.range.start.x, end: l.range.end.x, startY: l.range.start.y, endY: l.range.end.y })
        }
      })
    }
    return out
  }
  return { term, linksOn, count: () => providers.length }
}

describe('s3:// links are gated on the server config, per hover', () => {
  // The regex blocks above test `S3_URI_RE` in isolation, which stays valid
  // whether or not a link is ever offered. Without this block the gate in
  // `attachXtermFileLinks` would have zero coverage — and a terminal that
  // underlines `s3://` on an install with no OSS host sends the user to a 503.
  const line = '  s3://example-bucket/temp/report_progress_2026-09-02_v3.html'

  it('offers no s3 link while the gate is shut', () => {
    setOssConfigured(false)
    const t = fakeTerm([line])
    attachXtermFileLinks(t.term as never, 'sid-1')
    expect(t.linksOn(1).filter((l) => l.text.startsWith('s3://'))).toEqual([])
  })

  it('offers the link once the gate opens, WITHOUT re-attaching', () => {
    // The regression this pins: the gate used to be read at registration time,
    // so a terminal attached before `/api/version` answered (or on a page load
    // where that request was lost in the tunnel) stayed dead for its whole
    // life — reloading the page was the only cure.
    setOssConfigured(false)
    const t = fakeTerm([line])
    attachXtermFileLinks(t.term as never, 'sid-1')
    expect(t.linksOn(1).filter((l) => l.text.startsWith('s3://'))).toEqual([])

    setOssConfigured(true)
    expect(t.linksOn(1).filter((l) => l.text.startsWith('s3://'))).toEqual([
      { text: line.trim(), start: 3, end: 2 + line.trim().length, startY: 1, endY: 1 },
    ])
  })

  it('leaves the file and http matchers working either way', () => {
    // The gate must silence exactly the s3 provider, not the composable.
    setOssConfigured(false)
    const t = fakeTerm(['edit backend/csm/api/files.py:32'])
    attachXtermFileLinks(t.term as never, 'sid-1')
    expect(t.linksOn(1).map((l) => l.text)).toEqual(['backend/csm/api/files.py'])
  })
})

describe('link ranges are measured in cells, not code units', () => {
  // Regression: `match.index` was used as the column directly. Every CJK glyph
  // ahead of a path shifts the real column one further right than its code-unit
  // index, so the underline drifted LEFT of the text — hovering the URI did
  // nothing while hovering the prose beside it opened the link. codex narrates
  // in Chinese around the paths it prints, so this was its normal case.
  beforeEach(() => setOssConfigured(true))
  afterEach(() => setOssConfigured(false))

  it('anchors an s3 URI that follows CJK prose', () => {
    // 17 wide glyphs ahead of the URI: code-unit index 21, cell column 39.
    const prose = '• 收到目标路径。我会上传最新版 报告到 '
    const uri = 's3://example-bucket/temp/'
    const t = fakeTerm([`${prose}${uri}，文件名保持不变。`])
    attachXtermFileLinks(t.term as never, 'sid-1')

    const link = t.linksOn(1).find((l) => l.text.startsWith('s3://'))
    expect(link).toEqual({ text: uri, start: 39, end: 38 + uri.length, startY: 1, endY: 1 })
    // Belt and braces: the naive mapping would have produced 22 — 17 columns
    // adrift — and the span must stay exactly as wide as the URI (all ASCII).
    expect(link!.end - link!.start + 1).toBe(uri.length)
  })

  it('anchors a file path that follows CJK prose', () => {
    const t = fakeTerm(['修改了 backend/csm/api/files.py 这个文件'])
    attachXtermFileLinks(t.term as never, 'sid-1')

    const link = t.linksOn(1).find((l) => l.text.endsWith('files.py'))
    // '修改了' = 3 wide glyphs (6 cells) + ' ' → the path starts at column 8.
    expect(link).toEqual({ text: 'backend/csm/api/files.py', start: 8, end: 31, startY: 1, endY: 1 })
  })

  it('is unchanged for a pure-ASCII line', () => {
    const t = fakeTerm(['see /etc/hosts.txt for details'])
    attachXtermFileLinks(t.term as never, 'sid-1')
    expect(t.linksOn(1)).toEqual([{ text: '/etc/hosts.txt', start: 5, end: 18, startY: 1, endY: 1 }])
  })

  it('returns nothing for a row past the end of the buffer', () => {
    const t = fakeTerm(['only one line'])
    attachXtermFileLinks(t.term as never, 'sid-1')
    expect(t.linksOn(9)).toEqual([])
  })
})

// ---------------------------------------------------------------------------
// Soft-wrapped URLs. A long OSS report link is cut by the TUI at the right
// edge and continues, indented, on the next row — no single row holds the
// whole URL, so the per-row regex alone leaves it dead text. These pin the
// stitch: continuation rows are joined into ONE link whose range spans rows.
// fakeLine pads text to `cols`; passing cols = text.length makes the row run
// exactly to its right edge, which is what a soft-wrap cut looks like.
// ---------------------------------------------------------------------------
describe('URLs soft-wrapped across rows are stitched into one link', () => {
  const URL1 = 'https://oss.example.com/example-bucket/sample_project/image_resolution_gener'
  const URL2 = 'alization_20261111/deliveries/report_v3/index.html'
  const FULL = URL1 + URL2

  function termWithWidths(lines: string[]) {
    const providers: { provideLinks(y: number, cb: (l: unknown[] | undefined) => void): void }[] = []
    const term = {
      registerLinkProvider: (p: never) => {
        providers.push(p)
        return { dispose() {} }
      },
      buffer: {
        active: {
          getLine: (i: number) => (lines[i] === undefined ? null : fakeLine(lines[i], lines[i].length)),
        },
      },
    }
    const linksOn = (y: number): FoundLink[] => {
      const out: FoundLink[] = []
      for (const p of providers) {
        p.provideLinks(y, (links) => {
          for (const l of (links ?? []) as { text: string; range: { start: { x: number; y: number }, end: { x: number; y: number } } }[]) {
            out.push({ text: l.text, start: l.range.start.x, end: l.range.end.x, startY: l.range.start.y, endY: l.range.end.y })
          }
        })
      }
      return out
    }
    return { term, linksOn }
  }

  it('extends an edge-cut URL with its continuation row', () => {
    const t = termWithWidths([`  ${URL1}`, `  ${URL2}`])
    attachXtermFileLinks(t.term as never, 'sid-1')
    const link = t.linksOn(1).find((l) => l.text.startsWith('https://'))
    expect(link).toEqual({
      text: FULL,
      start: 3,
      end: 2 + URL2.length,
      startY: 1,
      endY: 2,
    })
  })

  it('rebuilds the full URL when hovering the continuation row', () => {
    // The tail row alone looks like a bare relative path; the stitched http
    // link must be offered too (and, per registration order, win the hover).
    const t = termWithWidths([`  ${URL1}`, `  ${URL2}`])
    attachXtermFileLinks(t.term as never, 'sid-1')
    const link = t.linksOn(2).find((l) => l.text.startsWith('https://'))
    expect(link).toEqual({ text: FULL, start: 3, end: 2 + URL2.length, startY: 1, endY: 2 })
  })

  it('does NOT stitch when the first row stops short of the right edge', () => {
    // URL ended mid-row (padding beyond) — a next row starting with URL chars
    // is unrelated text, not a continuation.
    const t = fakeTerm([`see ${URL1}`, `${URL2}`])
    attachXtermFileLinks(t.term as never, 'sid-1')
    const http = t.linksOn(1).find((l) => l.text.startsWith('https://'))
    // Still the plain per-row match, ending on row 1.
    expect(http).toEqual({ text: URL1, start: 5, end: 4 + URL1.length, startY: 1, endY: 1 })
    // And the continuation row offers no stitched link back up to it.
    expect(t.linksOn(2).filter((l) => l.text.startsWith('https://'))).toEqual([])
  })

  it('stitches s3:// URIs across rows too (when the gate is open)', () => {
    const S1 = 's3://example-bucket/sample_project/image_resolution_generalization_2026111'
    const S2 = '1/deliveries/report_v3/index.html'
    setOssConfigured(true)
    const t = termWithWidths([`  ${S1}`, ` ${S2}`])
    attachXtermFileLinks(t.term as never, 'sid-1')
    const link = t.linksOn(1).find((l) => l.text.startsWith('s3://'))
    expect(link).toEqual({ text: S1 + S2, start: 3, end: 1 + S2.length, startY: 1, endY: 2 })
    setOssConfigured(false)
  })

  it('offers a wrapped S3 link when its end is left of its start', () => {
    setOssConfigured(true)
    const first = ' '.repeat(20) + 's3://example-bucket/reports/evaluation-summary-20261116/'
    const t = termWithWidths([first, 'index.html'])
    attachXtermFileLinks(t.term as never, 'sid-1')
    expect(t.linksOn(1).find((l) => l.text.startsWith('s3://'))?.text)
      .toBe('s3://example-bucket/reports/evaluation-summary-20261116/index.html')
    setOssConfigured(false)
  })

  it('stitches across three rows when the URL is that long', () => {
    const A = 'https://oss.example.com/bucket/'
    const B = 'a'.repeat(50)
    const C = 'b'.repeat(50)
    const D = '/report.html'
    const t = termWithWidths([A, B, C, D])
    attachXtermFileLinks(t.term as never, 'sid-1')
    const link = t.linksOn(1).find((l) => l.text.startsWith('https://'))
    expect(link).toEqual({
      text: A + B + C + D,
      start: 1,
      end: D.length,
      startY: 1,
      endY: 4,
    })
  })
})
