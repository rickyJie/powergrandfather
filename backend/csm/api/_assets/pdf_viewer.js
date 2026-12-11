// PDF viewer for /api/files/preview?path=*.pdf, rendered with the vendored
// pdf.js (see _assets/pdfjs/VENDOR.md).
//
// Why a renderer at all, rather than handing the bytes to the browser: Chrome
// on the desktop has a built-in PDF plugin and needs none of this. Android
// WebView — which is what the phone app is — has NO PDF renderer, so a
// navigation to application/pdf is classified as a download, and a WebView
// with no DownloadListener drops a download silently. That is the whole of the
// "tapping a PDF does nothing" report: not a broken link, a viewer that only
// ever existed on one of the two platforms.
//
// Three things here are about the tunnel rather than about PDFs:
//   * range-based loading, so a 46 MB paper costs a few hundred KB to open;
//   * lazy per-page render, so page 200 costs nothing until it is on screen;
//   * an explicit zoom control, because pinch scales the TOP-level page and
//     this viewer lives inside an iframe — the same reason image previews had
//     to be routed out to a native viewer.

import * as pdfjsLib from "/api/files/_pdfjs/pdf.min.mjs";

pdfjsLib.GlobalWorkerOptions.workerSrc = "/api/files/_pdfjs/pdf.worker.min.mjs";

(function () {
  var root = document.getElementById("pdf-root");
  if (!root) return;
  var pagesEl = document.getElementById("pdf-pages");
  var statusEl = document.getElementById("pdf-status");
  var pageLabel = document.getElementById("pdf-page-label");
  var zoomLabel = document.getElementById("pdf-zoom-label");
  var btnIn = document.getElementById("pdf-zoom-in");
  var btnOut = document.getElementById("pdf-zoom-out");
  var btnFit = document.getElementById("pdf-zoom-fit");

  var src = root.getAttribute("data-src");
  // Cap at 2 rather than the device's real ratio. A 3x phone panel triples the
  // pixels per page for a difference nobody reports seeing, and the canvases
  // are the entire memory cost of this view.
  var dpr = Math.min(window.devicePixelRatio || 1, 2);

  var doc = null;
  var pageCount = 0;
  var zoom = 1; // multiplier ON TOP of fit-width
  var fitScale = 1; // css px per pdf unit at zoom 1
  var entries = []; // { el, canvas, textEl, viewport, rendering, task, rendered }
  var observer = null;
  var renderToken = 0;

  function setStatus(text, isError) {
    if (!statusEl) return;
    statusEl.textContent = text || "";
    statusEl.className = "pdf-status" + (isError ? " is-error" : "");
    statusEl.style.display = text ? "" : "none";
  }

  function updateZoomLabel() {
    if (zoomLabel) zoomLabel.textContent = Math.round(fitScale * zoom * 100) + "%";
  }

  /** Width available to a page, in CSS px. */
  function availableWidth() {
    var pad = 24; // .pdf-pages horizontal padding, both sides
    return Math.max(120, pagesEl.clientWidth - pad);
  }

  /**
   * Lay out every page at the current scale WITHOUT rendering: each page's
   * box is sized from its own viewport so the scroll height is correct from
   * the first frame. Getting this wrong is what makes a lazy PDF viewer jump
   * under your thumb as pages resolve.
   */
  async function layout() {
    var token = ++renderToken;
    var first = await doc.getPage(1);
    var base = first.getViewport({ scale: 1 });
    fitScale = availableWidth() / base.width;
    updateZoomLabel();

    // Drop any in-flight render: its viewport is now stale.
    for (var i = 0; i < entries.length; i++) discard(entries[i]);
    if (observer) observer.disconnect();
    pagesEl.textContent = "";
    entries = [];

    var scale = fitScale * zoom;
    for (var n = 1; n <= pageCount; n++) {
      var el = document.createElement("div");
      el.className = "pdf-page";
      el.setAttribute("data-page", String(n));
      // Page 1's dimensions stand in for the rest until each page reports its
      // own; most documents are uniform, and a page that is not corrects
      // itself the moment it renders.
      el.style.width = Math.floor(base.width * scale) + "px";
      el.style.height = Math.floor(base.height * scale) + "px";
      pagesEl.appendChild(el);
      entries.push({ el: el, num: n, rendered: false, task: null });
    }
    if (token !== renderToken) return;

    observer = new IntersectionObserver(onIntersect, {
      root: pagesEl,
      // Render a screen ahead, so scrolling at a normal speed never shows an
      // empty box. Not more: each page is a range fetch over the tunnel, and
      // at 200% a figure-heavy paper pulled 9 MB before the first screen was
      // even readable.
      rootMargin: "100% 0px",
    });
    for (var k = 0; k < entries.length; k++) observer.observe(entries[k].el);
    updatePageLabel();
  }

  function onIntersect(records) {
    for (var i = 0; i < records.length; i++) {
      var entry = entries[Number(records[i].target.getAttribute("data-page")) - 1];
      if (!entry) continue;
      if (records[i].isIntersecting) renderPage(entry);
      else discard(entry);
    }
    updatePageLabel();
  }

  /**
   * Free a page's pixels. Without this a long document accumulates every
   * canvas it has ever shown — at 2x DPR an A4 page is ~12 MB, so 40 pages is
   * half a gigabyte and the phone kills the tab rather than the canvas.
   */
  function discard(entry) {
    if (!entry) return;
    if (entry.task) {
      try {
        entry.task.cancel();
      } catch (e) {
        /* already settled */
      }
      entry.task = null;
    }
    if (entry.rendered) {
      entry.el.textContent = "";
      entry.rendered = false;
    }
  }

  async function renderPage(entry) {
    if (entry.rendered || entry.task) return;
    var token = renderToken;
    var page;
    try {
      page = await doc.getPage(entry.num);
    } catch (e) {
      return;
    }
    if (token !== renderToken) return;

    var scale = fitScale * zoom;
    var viewport = page.getViewport({ scale: scale });
    entry.el.style.width = Math.floor(viewport.width) + "px";
    entry.el.style.height = Math.floor(viewport.height) + "px";
    // pdf.js's text layer positions its spans against this custom property.
    entry.el.style.setProperty("--scale-factor", String(scale));

    var canvas = document.createElement("canvas");
    canvas.className = "pdf-canvas";
    canvas.width = Math.floor(viewport.width * dpr);
    canvas.height = Math.floor(viewport.height * dpr);
    canvas.style.width = Math.floor(viewport.width) + "px";
    canvas.style.height = Math.floor(viewport.height) + "px";
    var ctx = canvas.getContext("2d");

    var task = page.render({
      canvasContext: ctx,
      viewport: viewport,
      transform: dpr === 1 ? null : [dpr, 0, 0, dpr, 0, 0],
    });
    entry.task = task;
    try {
      await task.promise;
    } catch (e) {
      entry.task = null;
      return; // cancelled by a re-layout, or a broken page — leave the box empty
    }
    entry.task = null;
    if (token !== renderToken) return;

    entry.el.textContent = "";
    entry.el.appendChild(canvas);
    entry.rendered = true;

    // Text layer: selectable, searchable transparent text over the canvas.
    // Best-effort — a build without it still renders the page, and that is a
    // better failure than no page at all.
    try {
      var textContent = await page.getTextContent();
      if (token !== renderToken || !entry.rendered) return;
      var layer = document.createElement("div");
      layer.className = "textLayer";
      if (typeof pdfjsLib.TextLayer === "function") {
        var tl = new pdfjsLib.TextLayer({
          textContentSource: textContent,
          container: layer,
          viewport: viewport,
        });
        await tl.render();
      } else if (typeof pdfjsLib.renderTextLayer === "function") {
        await pdfjsLib.renderTextLayer({
          textContentSource: textContent,
          container: layer,
          viewport: viewport,
        }).promise;
      } else {
        return;
      }
      if (token !== renderToken || !entry.rendered) return;
      entry.el.appendChild(layer);
    } catch (e) {
      /* no text layer on this page */
    }
  }

  /** Which page is under the middle of the viewport. */
  function updatePageLabel() {
    if (!pageLabel || !entries.length) return;
    var mid = pagesEl.scrollTop + pagesEl.clientHeight / 2;
    var current = 1;
    for (var i = 0; i < entries.length; i++) {
      if (entries[i].el.offsetTop <= mid) current = i + 1;
      else break;
    }
    pageLabel.textContent = current + " / " + pageCount;
  }

  function setZoom(next) {
    var clamped = Math.min(6, Math.max(0.25, next));
    if (Math.abs(clamped - zoom) < 0.001) return;
    // Keep the page you were reading under your thumb across a zoom step.
    var anchor = pagesEl.scrollTop / Math.max(1, pagesEl.scrollHeight);
    zoom = clamped;
    layout().then(function () {
      pagesEl.scrollTop = anchor * pagesEl.scrollHeight;
      updatePageLabel();
    });
  }

  if (btnIn) btnIn.addEventListener("click", function () { setZoom(zoom * 1.25); });
  if (btnOut) btnOut.addEventListener("click", function () { setZoom(zoom / 1.25); });
  if (btnFit) btnFit.addEventListener("click", function () { setZoom(1); });
  pagesEl.addEventListener("scroll", updatePageLabel, { passive: true });

  var resizeTimer = null;
  window.addEventListener("resize", function () {
    if (resizeTimer) clearTimeout(resizeTimer);
    // Rotating the phone fires a burst of these; only the last one matters.
    resizeTimer = setTimeout(function () {
      if (doc) layout();
    }, 150);
  });

  setStatus("Loading…");
  pdfjsLib
    .getDocument({
      url: src,
      // The three options that make a big file usable over the tunnel:
      // fetch by range, do not speculatively pull the rest, and do not open
      // with a full-body stream. The server answers 206, which is what makes
      // this legal — verified against /api/files/inline and /api/files/raw.
      disableAutoFetch: true,
      disableStream: true,
      rangeChunkSize: 262144,
    })
    .promise.then(
      function (pdf) {
        doc = pdf;
        pageCount = pdf.numPages;
        setStatus("");
        return layout();
      },
      function (err) {
        setStatus(
          "Could not open this PDF" + (err && err.message ? ": " + err.message : ""),
          true,
        );
      },
    );
})();
