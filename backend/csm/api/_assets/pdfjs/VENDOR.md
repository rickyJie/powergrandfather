# Vendored pdf.js

| | |
|---|---|
| Package | `pdfjs-dist` |
| Version | 4.10.38 |
| Build | `legacy/build/` (NOT `build/`) |
| Files | `pdf.min.mjs`, `pdf.worker.min.mjs` |
| Licence | Apache-2.0, see `LICENSE` |

Refresh with:

```bash
cd /tmp && npm pack pdfjs-dist@<version>
tar xzf pdfjs-dist-<version>.tgz \
    package/legacy/build/pdf.min.mjs \
    package/legacy/build/pdf.worker.min.mjs \
    package/LICENSE
cp package/legacy/build/pdf.*.mjs package/LICENSE \
   backend/csm/api/_assets/pdfjs/
```

## Why vendored rather than a CDN

The console is loopback-only behind an SSH tunnel and is expected to work
with no outbound internet — the preview shell has been CDN-free from the
start (`files.py` module docstring). A CDN script would make the PDF viewer
the one page that needs the open internet, and it would fail exactly where
it is most wanted: on the phone, on a train.

## Why the `legacy` build specifically

pdf.js ≥ 4 calls `Promise.withResolvers`, which lands in Chromium 119
(Nov 2023). The default build assumes it; the `legacy` build ships the
core-js polyfill inline, which is verifiable in the bundle:

```
s({target:"Promise",stat:!0},{withResolvers:function withResolvers(){…
```

The Android WebView version on any given handset is not ours to choose —
it updates through the Play Store and can sit years behind. A silent blank
page there would be indistinguishable from the bug this feature fixes, so
we pay ~200 KB for the polyfilled build rather than guess.

## Not vendored

`cmaps/` (~1.3 MB, ~200 files) and `standard_fonts/` (~500 KB). They are
needed only for PDFs that use predefined CJK encodings or that omit the 14
standard fonts. arXiv output embeds its fonts, which is the corpus this was
built for. If a CJK PDF renders with missing glyphs, that is the fix: add
the directories and point `cMapUrl` / `standardFontDataUrl` at them.
